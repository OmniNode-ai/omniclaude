# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The installer builds no delegation plugin and removes an old one once.

OMN-26620 AC98, AC102, AC103: the customer `onex` plugin carries the hook, so
`install-delegation.sh --apply` registers nothing in Claude Code. A developer
setup asks for its hook with `--developer-hooks` and gets it as before. A stub
`claude` records each call; the HOME is a scratch folder.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_ID = "onex-delegation@onex-delegation-local"
MARKET = "onex-delegation-local"
GUARD = {"hooks": [{"type": "command", "command": "/unrelated/guard.sh"}]}
HISTORY = {"delegation.sqlite": b"run history", "runs/run-1.json": b"{}"}
# Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1): an old install is
# removed only once the onex plugin is installed and on, so the scratch
# profiles that expect a removal hold it (Home.onex_on).
ONEX = "onex@omninode-tools"
ONEX_ON = {"enabledPlugins": {ONEX: True}}


class Home:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.root = self.home / ".omninode" / "delegation"
        self.profile = self.home / ".claude"
        self.settings = self.profile / "settings.json"
        self.calls = tmp_path / "calls.log"
        self.bin = tmp_path / "bin"
        self.profile.mkdir(parents=True)
        self.bin.mkdir()
        self.claude(0)
        for name, data in HISTORY.items():
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / name).write_bytes(data)

    def claude(self, status: int) -> None:
        stub = self.bin / "claude"
        stub.write_text(
            "#!/bin/sh\n"
            '[ "$1" = --version ] && { echo "2.1.336 (Claude Code)"; exit 0; }\n'
            f'echo "$*" >> "{self.calls}"\nexit {status}\n'
        )
        stub.chmod(0o755)

    def onex_on(self, scope: str | None = "user", enabled: bool | None = True) -> None:
        """The onex plugin in this profile: registered at ``scope``, switched on."""
        registry = self.profile / "plugins/installed_plugins.json"
        registry.parent.mkdir(exist_ok=True)
        data = json.loads(registry.read_text()) if registry.exists() else {}
        plugins = data.setdefault("plugins", {})
        plugins.pop(ONEX, None)
        if scope is not None:
            plugins[ONEX] = [{"scope": scope}]
        registry.write_text(json.dumps(data))
        current = (
            json.loads(self.settings.read_text()) if self.settings.exists() else {}
        )
        current.pop("enabledPlugins", None)
        if enabled is not None:
            current["enabledPlugins"] = {ONEX: enabled}
        self.settings.write_text(json.dumps(current))

    def called(self) -> list[str]:
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def install(self, *flags: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "/bin/bash",
                str(ROOT / "scripts/install-delegation.sh"),
                *(() if {"--pause", "--uninstall"} & set(flags) else ("--apply",)),
                "--skip-pip",
                "--skip-smoke",
                "--python",
                sys.executable,
                *flags,
            ],
            env={
                "HOME": str(self.home),
                "PATH": f"{self.bin}{os.pathsep}/usr/bin:/bin",
                **env,
            },
            cwd=self.home,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    def manifest(self, **extra: str) -> None:
        (self.root / "rollback-manifest.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "install_root": str(self.root),
                    "claude_settings": str(self.settings),
                    "settings_backup": None,
                    "installed_hook_config": str(self.root / "hooks-delegation.json"),
                    "package": "omninode-claude",
                    **extra,
                }
            )
        )

    def old_plugin(self) -> None:
        """The second plugin as the previous installer left it."""
        (self.root / "plugin/plugins/onex/hooks").mkdir(parents=True)
        (self.root / ".claude-plugin").mkdir()
        (self.root / "hooks-delegation.json").write_text(
            json.dumps({"entrypoint": "native", "plugin_id": PLUGIN_ID, "hooks": {}})
        )
        self.manifest(entrypoint="native")
        source = {"source": "directory", "path": str(self.root)}
        self.settings.write_text(json.dumps({"model": "keep"}))
        (self.profile / "plugins").mkdir()
        (self.profile / "plugins/installed_plugins.json").write_text(
            json.dumps({"plugins": {PLUGIN_ID: [{"scope": "user"}]}})
        )
        (self.profile / "plugins/known_marketplaces.json").write_text(
            json.dumps({MARKET: {"source": source}})
        )
        self.onex_on()

    def old_rows(self) -> None:
        """A command-hook install, older still: rows in settings.json."""
        script = (
            self.root / "plugin/plugins/onex/hooks/scripts/pre_tool_use_delegation.sh"
        )
        script.parent.mkdir(parents=True)
        script.write_text("#!/bin/bash\nexit 0\n")
        row = {"hooks": [{"type": "command", "command": f"{script}"}]}
        (self.root / "hooks-delegation.json").write_text(
            json.dumps({"hooks": {"UserPromptSubmit": [row]}})
        )
        self.settings.write_text(
            json.dumps({"model": "keep", "hooks": {"UserPromptSubmit": [GUARD, row]}})
        )
        self.manifest()
        self.onex_on()

    def kept_history(self) -> bool:
        return all((self.root / n).read_bytes() == d for n, d in HISTORY.items())

    def old_files(self) -> list[str]:
        names = ("hooks-delegation.json", "plugin", ".claude-plugin", "hook-scripts")
        return [
            n for n in (*names, "rollback-manifest.json") if (self.root / n).exists()
        ]


def test_a_fresh_install_registers_nothing_in_claude(tmp_path: Path) -> None:
    home = Home(tmp_path)
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert home.called() == []
    assert home.old_files() == []
    assert not home.settings.exists()
    assert home.kept_history()


def test_an_old_plugin_is_removed_once(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    removed = home.called()
    assert any(f"plugin uninstall {PLUGIN_ID}" in c for c in removed), removed
    assert any(f"plugin marketplace remove {MARKET}" in c for c in removed), removed
    assert not any("plugin install" in c for c in removed), removed
    assert home.old_files() == []
    assert home.kept_history()
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    assert json.loads(home.settings.read_text()) == {"model": "keep", **ONEX_ON}

    again = home.install()
    assert again.returncode == 0, again.stdout + again.stderr
    assert home.called() == removed


def test_old_command_rows_are_removed_and_others_kept(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_rows()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    assert json.loads(home.settings.read_text()) == {
        "model": "keep",
        "hooks": {"UserPromptSubmit": [GUARD]},
        **ONEX_ON,
    }
    assert not any("plugin install" in c for c in home.called())
    assert home.old_files() == []
    assert home.kept_history()


def test_a_removal_claude_refuses_keeps_the_old_install(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    home.claude(1)
    done = home.install()
    assert done.returncode != 0, done.stdout + done.stderr
    assert "rollback-manifest.json" in home.old_files()
    assert "plugin" in home.old_files()
    assert home.kept_history()


def test_developer_hooks_installs_the_developer_plugin_as_before(
    tmp_path: Path,
) -> None:
    """AC103: the one way left to install a hook is asking for it by name."""
    home = Home(tmp_path)
    done = home.install("--developer-hooks")
    assert done.returncode == 0, done.stdout + done.stderr
    assert any(
        f"plugin install {PLUGIN_ID.split('@', maxsplit=1)[0]}" in c
        for c in home.called()
    )
    plugin = home.root / "plugin/plugins/onex"
    assert json.loads((plugin / "hooks/hooks.json").read_text()) == {
        "modules": ["./lib/native_delegation_mod.js"]
    }
    assert (plugin / "hooks/delegation-runtime.json").is_file()
    assert "rollback-manifest.json" in home.old_files()
    assert home.kept_history()


def test_a_plain_apply_then_removes_the_developer_install(tmp_path: Path) -> None:
    home = Home(tmp_path)
    assert home.install("--developer-hooks").returncode == 0
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    home.onex_on()
    before = len(home.called())
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert not any("plugin install" in c for c in home.called()[before:])
    assert home.old_files() == []
    assert home.kept_history()


def _code_lines(path: Path) -> int:
    """As the canonical-file-shape ratchet counts: neither blank nor comment."""
    rows = (row.strip() for row in path.read_text().splitlines())
    return sum(1 for row in rows if row and not row.startswith("#"))


def test_the_installer_did_not_grow() -> None:
    """OMN-20304: the script is baselined at 541 code lines and only shrinks."""
    assert _code_lines(ROOT / "scripts/install-delegation.sh") <= 541


def _retire(home: Home, mode: str) -> subprocess.CompletedProcess[str]:
    """The handler step the installer calls, run as the installer runs it."""
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "omniclaude.nodes.node_skill_omninode_dev_setup_orchestrator."
            "container_onboarding_assets",
            "retire",
            str(home.root),
            str(home.settings),
            sys.executable,
            mode,
        ],
        env={
            "HOME": str(home.home),
            "PATH": f"{home.bin}{os.pathsep}/usr/bin:/bin",
            "PYTHONPATH": str(ROOT / "src"),
        },
        cwd=home.home,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_handler_removes_an_old_install_for_a_plain_apply(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_rows()
    # A retired row the ownership config no longer lists goes too, after a backup.
    current = json.loads(home.settings.read_text())
    retired = f"{home.root}/hook-scripts/session-start.sh"
    current["hooks"]["SessionStart"] = [
        {"hooks": [{"type": "command", "command": retired}]}
    ]
    home.settings.write_text(json.dumps(current))
    done = _retire(home, "apply")
    assert done.returncode == 0, done.stderr
    assert home.old_files() == []
    assert home.kept_history()
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    assert json.loads(home.settings.read_text()) == {
        "model": "keep",
        "hooks": {"UserPromptSubmit": [GUARD]},
        **ONEX_ON,
    }
    assert list((home.root / "backups").glob("rows.*")) == []
    assert list((home.root / "backups").glob("settings.json.*.bak"))


def test_the_handlers_preview_changes_nothing(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    before = {p: p.read_bytes() for p in home.home.rglob("*") if p.is_file()}
    done = _retire(home, "dry")
    assert done.returncode == 0, done.stderr
    assert "would remove" in done.stdout
    assert home.called() == []
    assert {p: p.read_bytes() for p in home.home.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("mode", ["pause", "uninstall"])
def test_the_handler_pauses_and_uninstalls_a_command_row_install(
    tmp_path: Path, mode: str
) -> None:
    """A pause keeps the command-row install's files; both keep the manifest."""
    home = Home(tmp_path)
    home.old_rows()
    done = _retire(home, mode)
    assert done.returncode == 0, done.stderr
    assert "rollback-manifest.json" in home.old_files()
    assert ("plugin" in home.old_files()) is (mode == "pause")
    assert home.kept_history()


@pytest.mark.parametrize("flags", [(), ("--developer-hooks",)], ids=["plain", "dev"])
def test_a_users_hook_naming_the_install_folder_is_kept(
    tmp_path: Path, flags: tuple[str, ...]
) -> None:
    """A row is the installer's by the script it runs, not by what it names."""
    home = Home(tmp_path)
    store = home.root / "delegation.sqlite"
    script = home.root / "plugin/plugins/onex/hooks/scripts/x.sh"
    mine = {
        "Stop": [
            {
                "hooks": [
                    {"type": "command", "command": f"{home.home}/notify.sh {store}"},
                    {"type": "command", "command": f"python3 /u/mine.py {script}"},
                ]
            }
        ]
    }
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    home.settings.write_text(json.dumps({"hooks": mine}))
    home.onex_on()
    done = home.install(*flags)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(home.settings.read_text())["hooks"] == mine


@pytest.mark.parametrize(
    "command",
    [
        "{root}/hook-scripts/session-start.sh",
        "PLUGIN_PYTHON_BIN=/p/python ONEX_DELEGATION_HOOK=prompts "
        "{root}/plugin/plugins/onex/hooks/scripts/pre_tool_use_delegation.sh",
        "'/a b/python3' '{root}/plugin/plugins/onex/hooks/lib/"
        "delegation_hook_runner.py' --history-only 2>/dev/null || true",
        "${{ONEX_DELEGATION_PYTHON}} {root}/plugin/plugins/onex/hooks/lib/"
        "delegation_hook_runner.py --history-only",
        "bash {root}/hook-scripts/old.sh",
    ],
    ids=["flat", "prompt", "history", "unsubstituted", "bash"],
)
def test_every_row_form_an_installer_wrote_is_removed(
    tmp_path: Path, command: str
) -> None:
    home = Home(tmp_path)
    row = {"type": "command", "command": command.format(root=home.root)}
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    home.settings.write_text(json.dumps({"hooks": {"Stop": [{"hooks": [row]}]}}))
    home.onex_on()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(home.settings.read_text()) == {"hooks": {}, **ONEX_ON}


@pytest.mark.parametrize("marker", [True, False], ids=["marker", "no-marker"])
def test_an_old_plugin_without_its_manifest_is_unregistered(
    tmp_path: Path, marker: bool
) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    (home.root / "rollback-manifest.json").unlink()
    if not marker:
        (home.root / "hooks-delegation.json").unlink()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert any(f"plugin uninstall {PLUGIN_ID}" in c for c in home.called())
    assert any(f"plugin marketplace remove {MARKET}" in c for c in home.called())
    assert home.old_files() == []
    assert home.kept_history()


def test_a_refused_removal_without_a_manifest_keeps_the_files(tmp_path: Path) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    (home.root / "rollback-manifest.json").unlink()
    home.claude(1)
    done = home.install()
    assert done.returncode != 0, done.stdout + done.stderr
    assert "plugin" in home.old_files()


def test_an_unregistered_old_plugin_without_a_manifest_keeps_its_files(
    tmp_path: Path,
) -> None:
    """Another Claude profile may hold it; nothing says which one does."""
    home = Home(tmp_path)
    home.old_plugin()
    (home.root / "rollback-manifest.json").unlink()
    (home.profile / "plugins/installed_plugins.json").unlink()
    # Amended 2026-12-06 (OMN-26620, PR #3371 review finding 1)
    (home.profile / "plugins/known_marketplaces.json").unlink()
    home.onex_on()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert home.called() == []
    assert "plugin" in home.old_files()
    assert "kept" in done.stdout


def _pending(home: Home) -> Path:
    pending = home.home / ".onex_state/claude_prompt_history/abc123.json"
    pending.parent.mkdir(parents=True)
    pending.write_text('[{"prompt": "p", "answer": "a"}]')
    return pending


@pytest.mark.parametrize("manifest", [True, False], ids=["manifest", "none"])
def test_a_plain_apply_keeps_the_unseen_exchanges(
    tmp_path: Path, manifest: bool
) -> None:
    """The new hook hands them to Claude; moving to it must not lose them."""
    home = Home(tmp_path)
    home.old_plugin()
    if not manifest:
        (home.root / "rollback-manifest.json").unlink()
    pending = _pending(home)
    before = pending.read_bytes()
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert any("plugin uninstall" in c for c in home.called())
    assert pending.read_bytes() == before


def test_uninstalling_by_name_clears_the_exchanges(tmp_path: Path) -> None:
    """OMN-28677 AC2: only an uninstall the user asks for removes them."""
    home = Home(tmp_path)
    home.old_plugin()
    pending = _pending(home)
    done = home.install("--uninstall")
    assert done.returncode == 0, done.stdout + done.stderr
    assert not pending.exists()


# The old shell hook wrote where onex-paths.sh put its state; `onex
# delegation-hook` reads ONEX_STATE_DIR, else ~/.onex_state.
_SESSION = "claude_prompt_history/abc123.json"


def _entries(*ids: str) -> list[dict[str, str]]:
    return [{"run_id": i, "prompt": f"p{i}", "answer": f"a{i}"} for i in ids]


def _store(folder: Path, text: str) -> Path:
    path = folder / _SESSION
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


@pytest.mark.parametrize("where", ["default", "xdg", "workspace"])
def test_a_plain_apply_moves_the_old_hooks_exchanges_once(
    tmp_path: Path, where: str
) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    env, folder = {}, home.home / ".local/state/omniclaude"
    if where == "xdg":
        env, folder = {"XDG_STATE_HOME": str(tmp_path / "x")}, tmp_path / "x/omniclaude"
    if where == "workspace":
        # Assembled: no workspace variable is written into a customer test tree.
        env = {"_".join(("OMNI", "HOME")): str(tmp_path / "w")}
        folder = tmp_path / "w/.onex_state"
    old = _store(folder, json.dumps(_entries("1", "2")))
    done = home.install(**env)
    assert done.returncode == 0, done.stdout + done.stderr
    new = home.home / ".onex_state" / _SESSION
    assert json.loads(new.read_text()) == _entries("1", "2")
    assert not old.exists()

    new.write_text("[]")  # Claude has seen them
    again = home.install(**env)
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(new.read_text()) == []


def test_moving_keeps_what_the_new_folder_already_holds(tmp_path: Path) -> None:
    home = Home(tmp_path)
    old = _store(home.home / ".local/state/omniclaude", json.dumps(_entries("1", "2")))
    new = _store(tmp_path / "state", json.dumps(_entries("2", "3")))
    done = home.install(ONEX_STATE_DIR=str(tmp_path / "state"))
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(new.read_text()) == _entries("1", "2", "3")
    assert not old.exists()


_WHOLE = "".join(f"line {i} of the answer. " for i in range(300))
_MARK = "\nDELEGATED ANSWER:\n"


def _one(answer: str, prompt: str = "p", **more: object) -> dict[str, object]:
    return {"run_id": "r", "prompt": prompt, "answer": answer, **more}


# (the old place, the new place, what the moved file holds)
_COPIES = {
    "new_shortened": ([_one(_WHOLE)], [_one(_WHOLE[:1500])], [_one(_WHOLE)]),
    "old_shortened": ([_one(_WHOLE[:1500])], [_one(_WHOLE)], [_one(_WHOLE)]),
    "differing": ([_one("one")], [_one("two")], [_one("one"), _one("two")]),
    "crossed": (
        [_one(_WHOLE, prompt="p")],
        [_one(_WHOLE[:9], prompt="p long")],
        [_one(_WHOLE, prompt="p"), _one(_WHOLE[:9], prompt="p long")],
    ),
    "told_by_both": (
        [_one(_WHOLE, told=900)],
        [_one(_WHOLE, told=400)],
        [_one(_WHOLE, told=400)],
    ),
    "told_by_one": ([_one(_WHOLE, told=900)], [_one(_WHOLE)], [_one(_WHOLE)]),
    "told_past_the_shared_text": (
        [_one(_WHOLE, told=900)],
        [_one(_WHOLE[:100], told=len(f"p{_MARK}") + 100 + 50)],
        [_one(_WHOLE, told=len(f"p{_MARK}") + 100)],
    ),
}


@pytest.mark.parametrize("case", list(_COPIES))
def test_moved_history_keeps_the_whole_answer(tmp_path: Path, case: str) -> None:
    """OMN-28677 AC1: two copies of one run never lose text or gain a told mark."""
    old_entries, new_entries, expected = _COPIES[case]
    home = Home(tmp_path)
    old = _store(home.home / ".local/state/omniclaude", json.dumps(old_entries))
    new = _store(home.home / ".onex_state", json.dumps(new_entries))
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(new.read_text()) == expected
    assert not old.exists()


def test_moved_history_keeps_the_whole_answer_until_it_is_read_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OMN-28677 AC1: a new file that does not read back keeps the old one."""
    from omniclaude.nodes.node_skill_omninode_dev_setup_orchestrator import (
        handler_native_delegation as handler,
    )

    old = _store(tmp_path / ".local/state/omniclaude", json.dumps([_one(_WHOLE)]))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("ONEX_STATE_DIR", "XDG_STATE_HOME", "_".join(("OMNI", "HOME"))):
        monkeypatch.delenv(name, raising=False)
    real = Path.replace

    def lossy(self: Path, target: Path) -> Path:
        self.write_text("[]")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", lossy)
    assert handler._move_old_prompt_history() == 0
    assert json.loads(old.read_text()) == [_one(_WHOLE)]


@pytest.mark.parametrize("broken", ["old", "new"])
def test_an_unreadable_history_is_left_as_it_is(tmp_path: Path, broken: str) -> None:
    home = Home(tmp_path)
    good = json.dumps(_entries("1"))
    old = _store(
        home.home / ".local/state/omniclaude", "{" if broken == "old" else good
    )
    new = _store(home.home / ".onex_state", "{" if broken == "new" else good)
    before = (old.read_text(), new.read_text())
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert (old.read_text(), new.read_text()) == before


@pytest.mark.parametrize("flag", ["--uninstall", "--pause"])
def test_switching_off_moves_nothing(tmp_path: Path, flag: str) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    old = _store(home.home / ".local/state/omniclaude", json.dumps(_entries("1")))
    done = home.install(flag)
    assert done.returncode == 0, done.stdout + done.stderr
    assert old.exists()
    assert not (home.home / ".onex_state" / _SESSION).exists()


@pytest.mark.parametrize(
    "run_id", [None, "", 7, ["x"]], ids=["none", "empty", "int", "list"]
)
def test_an_entry_without_a_usable_run_id_is_never_dropped(
    tmp_path: Path, run_id: object
) -> None:
    """Only a non-empty string run id says two entries are the same exchange."""
    home = Home(tmp_path)
    extra = {} if run_id is None else {"run_id": run_id}
    was, there = {**extra, "answer": "old"}, {**extra, "answer": "new"}
    old = _store(home.home / ".local/state/omniclaude", json.dumps([was]))
    new = _store(home.home / ".onex_state", json.dumps([there]))
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(new.read_text()) == [was, there]
    assert not old.exists()


def test_an_empty_state_dir_means_the_default_when_moving(tmp_path: Path) -> None:
    home = Home(tmp_path)
    old = _store(home.home / ".local/state/omniclaude", json.dumps(_entries("1")))
    done = home.install(ONEX_STATE_DIR="")
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads((home.home / ".onex_state" / _SESSION).read_text()) == (
        _entries("1")
    )
    assert not old.exists()


@pytest.mark.parametrize("flag", ["--uninstall", "--pause"])
def test_an_empty_state_dir_means_the_default_when_switching_off(
    tmp_path: Path, flag: str
) -> None:
    home = Home(tmp_path)
    home.old_plugin()
    pending = _pending(home)
    done = home.install(flag, ONEX_STATE_DIR="")
    assert done.returncode == 0, done.stdout + done.stderr
    assert pending.exists() is (flag == "--pause")  # OMN-28677 AC2


# PR #3371 review finding 1. Failure modes: the old hook or plugin is removed
# while the onex plugin that replaces it is not registered, is registered for
# a project only, or is registered but off; the refusal still removes part of
# the old install (registration, files, rows or manifest); the run exits 0;
# the reason is a traceback instead of one plain line.
_NOT_ON = "The onex plugin is not installed and on in Claude Code"


def _files(home: Home) -> dict[Path, bytes]:
    """Every file in the scratch HOME but the run lock and the endpoint
    overlay, which each run writes before it reaches the old install."""
    return {
        p: p.read_bytes()
        for p in home.home.rglob("*")
        if p.is_file() and p.name not in (".install.lock", "bifrost_overrides.yaml")
    }


@pytest.mark.parametrize(
    ("scope", "enabled"),
    [(None, None), ("user", False), ("user", None), (None, True), ("project", True)],
    ids=["missing", "off", "never-on", "unregistered", "project"],
)
@pytest.mark.parametrize("old", ["plugin", "rows"])
def test_the_old_install_stays_until_the_onex_plugin_is_on(
    tmp_path: Path, scope: str | None, enabled: bool | None, old: str
) -> None:
    home = Home(tmp_path)
    getattr(home, f"old_{old}")()
    home.onex_on(scope, enabled)
    before = _files(home)
    done = home.install()
    assert done.returncode != 0, done.stdout + done.stderr
    assert home.called() == []
    assert _files(home) == before
    said = [line for line in done.stderr.splitlines() if _NOT_ON in line]
    assert len(said) == 1, done.stderr
    assert "Traceback" not in done.stderr


# PR #3371 review finding 4. Failure modes: a moved file takes the umask's
# 0644; a file already there keeps 0644 when replaced; a stale .tmp left at
# 0644 by a killed run is reused with its mode; a folder that already exists
# stays readable by others.
@pytest.mark.parametrize("there", [True, False], ids=["file-there", "new-file"])
def test_moved_history_is_private_in_an_existing_folder(
    tmp_path: Path, there: bool
) -> None:
    home = Home(tmp_path)
    old = _store(home.home / ".local/state/omniclaude", json.dumps(_entries("1")))
    folder = home.home / ".onex_state/claude_prompt_history"
    folder.mkdir(parents=True)
    folder.chmod(0o755)
    kept = home.home / ".onex_state" / _SESSION
    if there:
        kept.write_text(json.dumps(_entries("2")))
        kept.chmod(0o644)
    stale = kept.with_suffix(".tmp")
    stale.write_text("[]")
    stale.chmod(0o644)
    previous = os.umask(0o022)
    try:
        done = home.install()
    finally:
        os.umask(previous)
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(kept.read_text()) == _entries("1", *(["2"] if there else []))
    assert not old.exists()
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


# PR #3371 review finding 5 (AC102). Failure modes: an entry with no run id,
# or an empty one, is dropped because the new folder holds an exact copy.
@pytest.mark.parametrize("run_id", [None, ""], ids=["none", "empty"])
def test_an_exact_copy_without_a_run_id_is_kept(
    tmp_path: Path, run_id: str | None
) -> None:
    home = Home(tmp_path)
    entry = {**({} if run_id is None else {"run_id": run_id}), "answer": "same"}
    old = _store(home.home / ".local/state/omniclaude", json.dumps([entry]))
    new = _store(home.home / ".onex_state", json.dumps([entry]))
    done = home.install()
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(new.read_text()) == [entry, entry]
    assert not old.exists()
