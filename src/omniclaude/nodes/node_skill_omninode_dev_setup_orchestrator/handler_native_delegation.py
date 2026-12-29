# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Own the native plugin artifact and its vendor registration lifecycle."""

from __future__ import annotations

import datetime
import fcntl
import fnmatch
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from omniclaude.nodes.node_skill_omninode_dev_setup_orchestrator.models.model_native_delegation import (
    ModelNativeDelegationRequest,
    ModelNativeDelegationResult,
)

PLUGIN_ID = "onex-delegation@onex-delegation-local"
MARKETPLACE = "onex-delegation-local"
# The customer plugin that carries the delegation hook (OMN-26620 AC98).
CUSTOMER_PLUGIN = "onex@omninode-tools"
NOT_ON = (
    "The onex plugin is not installed and on in Claude Code, so the earlier "
    "delegation setup is kept. Turn the onex plugin on, then run this again."
)


def _read(path: Path) -> dict:
    return json.loads(path.read_text()) if path.is_file() else {}


def _write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2) + "\n")


def _owned(root: Path, relative: str) -> Path:
    """``root / relative``, refusing a symlink at it or at any folder below root.

    A link planted at a fixed install path would send the write to its target.
    """
    path = root
    for part in Path(relative).parts:
        path = path / part
        if path.is_symlink():
            raise ValueError(f"Refusing to write through a symlink at {path}.")
    return path


def _vendor(*args: str) -> None:
    # Plugin management, no prompt or model call: this node's contract declares
    # descriptor.agent_invocation for it (canonical-inference gate carve-out).
    completed = subprocess.run(
        ["claude", "--setting-sources", "", "plugin", *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if completed.returncode:
        raise RuntimeError(completed.stderr or completed.stdout)


def _registered(settings: Path, plugin: str) -> bool:
    """Whether this profile's plugin registry holds ``plugin`` for the user."""
    try:
        registry = _read(settings.parent / "plugins/installed_plugins.json")
        rows = registry.get("plugins", {}).get(plugin)
    except (OSError, ValueError, AttributeError):
        return False
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("scope") == "user" for row in rows
    )


def _customer_plugin_on(settings: Path) -> bool:
    """Whether the onex plugin is registered for the user and switched on."""
    try:
        enabled = _read(settings).get("enabledPlugins")
    except (OSError, ValueError, AttributeError):
        return False
    return (
        isinstance(enabled, dict)
        and enabled.get(CUSTOMER_PLUGIN) is True
        and _registered(settings, CUSTOMER_PLUGIN)
    )


def _clear_pending_prompt_history() -> None:
    """Remove every pending prompt history file omnimarket's prompt handler kept.

    The store is HandlerPromptDelegate's: one JSON list per session at
    ``${ONEX_STATE_DIR:-~/.onex_state}/claude_prompt_history/<hash>.json``,
    written under an flock on the sibling ``<hash>.lock``. Each file is removed
    under that same lock, so a hook writing at this moment is not lost half
    way; the lock files stay. A ``<hash>.tmp`` is the handler's write in
    flight (it writes the .tmp, then renames it over the .json); a hook killed
    between the two leaves it, so it is cleared the same way (OMN-23413
    Amendment 17, round 4).

    The directory is resolved exactly as ``HandlerPromptDelegate._history_file``
    in omnimarket resolves it, from this process's environment. What that
    cannot cover: a hook that ran with a different ``ONEX_STATE_DIR`` (or
    ``HOME``) than the process running off wrote elsewhere and is not found; and
    a Claude session already running keeps the hooks it loaded and can record
    again after off. Both are known limits, not built around.
    """
    store = _current_state() / "claude_prompt_history"
    if not store.is_dir():
        return
    for pending in (*store.glob("*.json"), *store.glob("*.tmp")):
        with open(pending.with_suffix(".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending.unlink(missing_ok=True)


def _history_entries(path: Path) -> list | None:
    """The exchanges in one pending file; None when it cannot be read as a list."""
    try:
        entries = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError):
        return None
    return entries if isinstance(entries, list) else None


def _run_id(entry: object) -> str:
    """The id that makes two entries the same exchange; "" when there is none."""
    value = entry.get("run_id") if isinstance(entry, dict) else None
    return value if isinstance(value, str) else ""


def _same_run(entry: object, other: object) -> object:
    """The one exchange two copies of a run amount to, or None to keep both.

    ``entry`` is the old place's copy, ``other`` the new place's. One must begin
    with the other, prompt and answer each, and the longer stays. "told" (how far
    a part-wise hand-over got, omnimarket OMN-28671) is the smaller of the two
    marks and never past the text both copies hold.
    """
    if entry == other:
        return other
    if not (isinstance(entry, dict) and isinstance(other, dict)):
        return None
    old, new = (
        [str(copy.get(key, "")) for key in ("prompt", "answer")]
        for copy in (entry, other)
    )
    if all(map(str.startswith, new, old)):
        chosen = dict(other)
    elif all(map(str.startswith, old, new)):
        chosen = dict(entry)
    else:
        return None
    marks = [copy.get("told") for copy in (entry, other)]
    shared = os.path.commonprefix(
        ["\nDELEGATED ANSWER:\n".join(copy) for copy in (old, new)]
    )
    told = min(*(m if type(m) is int else 0 for m in marks), len(shared))
    chosen.pop("told", None)
    return {**chosen, "told": told} if told > 0 else chosen


def _joined(earlier: list, there: list) -> list:
    """The old place's exchanges in front of the new place's, one per run.

    Only a run id makes two entries one exchange (AC102).
    """
    added, kept = [], list(there)
    for entry in earlier:
        run = _run_id(entry)
        for index, other in enumerate(kept):
            if run and _run_id(other) == run:
                merged = _same_run(entry, other)
                if merged is not None:
                    kept[index] = merged
                    break
        else:
            added.append(entry)
    return added + kept


def _current_state() -> Path:
    """Where ``onex delegation-hook`` keeps its state."""
    state = Path(os.environ.get("ONEX_STATE_DIR") or Path.home() / ".onex_state")
    return state


def _old_states() -> list[Path]:
    """Where the old shell hook kept it when ONEX_STATE_DIR was unset."""
    home = Path.home()
    old = [home / ".local" / "state" / "omniclaude"]
    for name, tail in (("XDG_STATE_HOME", "omniclaude"), ("OMNI_HOME", ".onex_state")):
        value = os.environ.get(name, "")
        if Path(value).is_absolute():
            old.append(Path(value) / tail)
    return old


def _waiting_notice() -> str:
    """How many exchanges still wait to be handed to Claude, and where."""
    lines = []
    stores = [s / "claude_prompt_history" for s in (_current_state(), *_old_states())]
    for store in dict.fromkeys(stores):
        counts = [_history_entries(path) for path in sorted(store.glob("*.json"))]
        waiting = [len(entries) for entries in counts if entries]
        if waiting:
            lines.append(
                f"{sum(waiting)} delegated exchange(s) from {len(waiting)} "
                f"session(s) still wait in {store}"
            )
        if unread := counts.count(None):
            lines.append(f"{unread} history file(s) in {store} could not be read")
    if lines:
        lines.append("they are kept; only --uninstall removes them")
    return "\n".join(lines)


def _move_old_prompt_history() -> int:
    """Move what the old shell hook kept to where ``onex delegation-hook`` reads.

    The shell hook ran with the folder its onex-paths.sh chose when
    ONEX_STATE_DIR was unset: ``$OMNI_HOME/.onex_state``, else
    ``$XDG_STATE_HOME/omniclaude``, else ``~/.local/state/omniclaude``. The
    command reads ``ONEX_STATE_DIR``, else ``~/.onex_state``. Each session's
    exchanges go in front of any already there, one per run (``_joined``), under
    the handler's own locks; the old file is deleted only after the new one was
    written and read back. A file either side cannot read is left alone.
    Returns how many session files moved.
    """
    target = _current_state() / "claude_prompt_history"
    moved = 0
    for state in _old_states():
        store = state / "claude_prompt_history"
        if not store.is_dir() or store.resolve() == target.resolve():
            continue
        for source in sorted(store.glob("*.json")):
            # Private, also when the folder was already there (review finding 4).
            target.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.chmod(0o700)
            kept = target / source.name
            with (
                open(source.with_suffix(".lock"), "a") as old_lock,
                open(kept.with_suffix(".lock"), "a") as new_lock,
            ):
                fcntl.flock(old_lock, fcntl.LOCK_EX)
                fcntl.flock(new_lock, fcntl.LOCK_EX)
                earlier, there = _history_entries(source), _history_entries(kept)
                if earlier is None or there is None:
                    continue
                if earlier:
                    joined = _joined(earlier, there)
                    temporary = kept.with_suffix(".tmp")
                    # 0600 whatever the umask, and also over a .tmp a killed
                    # run left with another mode (review finding 4).
                    fd = os.open(
                        temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600
                    )
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w") as out:
                        out.write(json.dumps(joined))
                    temporary.replace(kept)
                    if _history_entries(kept) != joined:
                        continue
                    moved += 1
                source.unlink(missing_ok=True)
    return moved


# The paths under the install root a run replaces: the hook config (or native
# marker), the plugin tree, the old flat copy and the marketplace metadata.
RUN_OWNED_PATHS = ("hooks-delegation.json", "plugin", "hook-scripts", ".claude-plugin")


def _delete(path: Path) -> None:
    """``rm -rf`` of one path: a link is removed, never followed."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def _snapshot(root: Path, settings: Path) -> Path:
    """Move this run's owned paths aside so a stopped run can put them back.

    The folder is the whole run state on disk, so a run killed outright, even
    part way through a restore, is put back by the next one (``_recover``):
    .claude-settings names the profile this run edits, each owned path is moved
    in or marked .absent.<name>, .settings.saved or .settings.absent is
    settings.json before this run, and .run-backup names the pre-install backup
    this run made.
    """
    folder = Path(tempfile.mkdtemp(prefix="install-tree.run.", dir=root / "backups"))
    (folder / ".claude-settings").write_text(f"{settings}\n")
    for name in RUN_OWNED_PATHS:
        if (root / name).exists() or (root / name).is_symlink():
            (root / name).rename(folder / name)
        else:
            (folder / f".absent.{name}").touch()
    return folder


def _restore(folder: Path, root: Path, settings: Path) -> Path:
    """Put back what the run that owns ``folder`` replaced.

    settings.json (to the profile that run edited), the owned install paths and,
    when that run made it, the pre-install backup no manifest names. Read only
    from the folder, so it serves a stopped run and a stale one alike. Returns
    the profile written back.
    """
    named = folder / ".claude-settings"
    if named.is_file():
        settings = Path(named.read_text().rstrip("\n"))
    saved, absent = folder / ".settings.saved", folder / ".settings.absent"
    # .settings.saved appears only once whole (renamed from .settings.part).
    if saved.is_file():
        shutil.copyfile(saved, settings)
    elif absent.exists():
        settings.unlink(missing_ok=True)
    saved.unlink(missing_ok=True)
    absent.unlink(missing_ok=True)
    for name in RUN_OWNED_PATHS:
        kept, marker = folder / name, folder / f".absent.{name}"
        if kept.exists() or kept.is_symlink():
            _delete(root / name)
            kept.rename(root / name)
        elif marker.exists():
            # Absent before that run: whatever is there now is that run's.
            _delete(root / name)
            marker.unlink()
        # Otherwise it is already back, or the snapshot never reached it.
    backup = None
    if (folder / ".run-backup").is_file():
        backup = Path((folder / ".run-backup").read_text().rstrip("\n"))
    shutil.rmtree(folder)
    # Only ever a backup this installer names; never a path from elsewhere.
    if (
        backup is not None
        and str(backup.parent) == str(root / "backups")
        and fnmatch.fnmatch(backup.name, "settings.json.*.bak")
    ):
        backup.unlink(missing_ok=True)
    return settings


def _recover(root: Path, settings: Path, dry: bool) -> None:
    """Put back the before-state of every run killed outright (no trap ran).

    Done before this run snapshots anything, or this run would save the
    half-installed state as its own before-state and orphan the old snapshot.
    """
    for run in sorted((root / "backups").glob("install-tree.run.*")):
        if not run.is_dir() or run.is_symlink():
            continue
        if dry:
            sys.stdout.write(
                "[DRY ] would restore a stale run snapshot left by an "
                f"interrupted run: {run}\n"
            )
            continue
        profile = _restore(run, root, settings)
        sys.stderr.write(
            f"[WARN] restored a stale run snapshot left by an interrupted run ({run}): "
            f"{profile} and the delegation files in {root} are back to their state "
            "before that run.\n"
        )


def _runs_installed_script(command: str, root: Path) -> bool:
    """Whether the program this row runs is a script an installer put in root.

    A row of the operator's own that only names a path there (the history
    file, say) is not one. Installers wrote ``[NAME=value ...] [interpreter]
    <root>/plugin|hook-scripts/...``.
    """
    try:
        words = shlex.split(command)
    except ValueError:
        return False
    while words and words[0].partition("=")[0].isidentifier() and "=" in words[0]:
        words.pop(0)
    if words:
        name = Path(words[0]).name
        if name in ("bash", "sh") or "python" in name.lower():
            words.pop(0)
    return bool(words) and words[0].startswith(
        (f"{root}/plugin/", f"{root}/hook-scripts/")
    )


def _save_settings(root: Path, settings: Path, folder: Path) -> str:
    """Back settings.json up once, snapshot it for this run, drop owned rows.

    The first install's backup is kept across re-installs, so --uninstall
    always reaches the true pre-install state; it is returned for the rollback
    manifest. The run's own snapshot lets a failed Claude install restore it
    exactly. Every unrelated hook and setting is preserved: the file is written
    only when an owned row was removed, and "hooks" itself is never added or
    dropped, so settings holding nothing of ours stay byte for byte the same.
    Values, non-ASCII included, are written as read, never escaped.
    """
    try:
        prior = _read(root / "rollback-manifest.json").get("settings_backup") or ""
    except (OSError, ValueError, AttributeError):
        prior = ""
    settings.parent.mkdir(parents=True, exist_ok=True)
    if not prior and settings.is_file():
        stamp = time.strftime("%Y%m%dT%H%M%S")
        backup = root / "backups" / f"settings.json.{stamp}.bak"
        (folder / ".run-backup").write_text(f"{backup}\n")
        shutil.copyfile(settings, backup)
        sys.stderr.write(f"[INFO] backed up existing settings → {backup}\n")
        prior = str(backup)
    if settings.is_file():
        shutil.copyfile(settings, folder / ".settings.part")
        (folder / ".settings.part").rename(folder / ".settings.saved")
    else:
        (folder / ".settings.absent").touch()
        return prior
    current = json.loads(settings.read_text(encoding="utf-8"))
    existing = current.get("hooks")
    if existing is None:
        return prior
    removed = False
    for event in list(existing):
        groups, changed = [], False
        for group in existing[event]:
            hooks = group.get("hooks", [])
            kept = [
                h
                for h in hooks
                if not _runs_installed_script(h.get("command") or "", root)
            ]
            if len(kept) != len(hooks):
                changed = True
                if not kept:
                    continue
            groups.append({**group, "hooks": kept})
        if changed:
            removed = True
            existing[event] = groups
            if not groups:
                existing.pop(event)
    if removed:
        settings.write_text(
            json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return prior


def _write_manifest(root: Path, settings: Path, backup: str) -> None:
    """Record what --uninstall needs; created_at and the first backup persist."""
    manifest = root / "rollback-manifest.json"
    created_at = datetime.datetime.now(datetime.UTC).isoformat()
    prior_backup = None
    try:
        prior = _read(manifest)
        created_at = prior.get("created_at", created_at)
        prior_backup = prior.get("settings_backup")
    except (OSError, ValueError, AttributeError):
        pass
    data = {
        "version": 1,
        "entrypoint": "native",
        "created_at": created_at,
        "install_root": str(root),
        "claude_settings": str(settings),
        "settings_backup": (backup or prior_backup) or None,
        "installed_hook_config": str(root / "hooks-delegation.json"),
        "package": "omninode-claude",
    }
    manifest.write_text(json.dumps(data, indent=2) + "\n")


def _classic_rollback(manifest_path: Path, preserve_history: bool) -> str:
    """Remove the exact command rows an older (classic) install registered.

    The same exact-command removal the classic installer always did, and the
    same as omnimarket's HandlerSetupClaude.rollback_hook_registration, so a
    classic install rolls back with or without omnimarket installed and this
    handler imports no other handler module (handler DI gate, OMN-21531).
    """
    manifest = json.loads(manifest_path.read_text())
    backup = manifest.get("settings_backup")
    settings = manifest.get("claude_settings")
    hooks_config = manifest.get("installed_hook_config")
    if not settings:
        raise SystemExit("rollback manifest missing claude_settings")
    settings_path = Path(settings)
    if not settings_path.exists():
        if backup and Path(backup).exists():
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_bytes(Path(backup).read_bytes())
            return f"restored missing {settings} from {backup}"
        return ""
    current = json.loads(settings_path.read_text(encoding="utf-8"))
    hook_cfg = {}
    if hooks_config and Path(hooks_config).exists():
        hook_cfg = json.loads(Path(hooks_config).read_text()).get("hooks", {})
    owned = {
        hook.get("command")
        for groups in hook_cfg.values()
        for group in groups
        for hook in group.get("hooks", [])
        if hook.get("command")
        and not (preserve_history and "--history-only" in hook["command"])
    }
    hooks = current.get("hooks", {})
    removed = False
    for event in list(hooks):
        filtered = []
        for group in hooks.get(event, []):
            kept = [h for h in group.get("hooks", []) if h.get("command") not in owned]
            removed = removed or len(kept) != len(group.get("hooks", []))
            if kept:
                filtered.append({**group, "hooks": kept})
        if filtered:
            hooks[event] = filtered
        else:
            hooks.pop(event, None)
    if not removed:
        return ""
    if hooks:
        current["hooks"] = hooks
    else:
        current.pop("hooks", None)
    if current:
        settings_path.write_text(
            json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return f"removed delegation hooks from {settings}"
    settings_path.unlink()
    return f"removed {settings} after clearing installer-managed hooks"


def _drop_leftover_rows(root: Path, settings: Path) -> None:
    """Drop every settings row naming the install root, after backing the file up.

    Rows an earlier installer wrote that its config no longer lists (retired
    hooks, the old hook-scripts/ copy). Other rows are left as written.
    """
    if f"{root}/" not in settings.read_text(encoding="utf-8"):
        return
    (root / "backups").mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="rows.", dir=root / "backups") as work:
        _save_settings(root, settings, Path(work))


class HandlerNativeDelegation:
    """Keep source, copied closure and vendor-owned cache on one identity."""

    def handle(
        self, request: ModelNativeDelegationRequest
    ) -> ModelNativeDelegationResult:
        root, settings = request.install_root, request.claude_settings
        operation, argument = request.operation, request.argument
        output = ""
        if operation == "prepare":
            self._prepare(request)
        elif operation == "retire":
            return self._retire(request)
        elif operation == "snapshot":
            output = str(_snapshot(root, settings))
        elif operation == "restore":
            _restore(Path(argument), root, settings)
        elif operation == "recover":
            _recover(root, settings, argument == "dry")
        elif operation == "settings":
            output = _save_settings(root, settings, Path(argument))
        else:
            _write_manifest(root, settings, argument)
            # The switch to native delegation hands nothing over by itself.
            output = _waiting_notice()
        return ModelNativeDelegationResult(native=True, output=output)

    def _prepare(self, request: ModelNativeDelegationRequest) -> None:
        root = request.install_root
        plugin = root / "plugin/plugins/onex"
        # Every fixed path is checked before anything is written.
        owned = {
            name: _owned(root, name)
            for name in (
                "plugin/plugins/onex/hooks/lib/native_delegation_mod.js",
                "plugin/plugins/onex/hooks/hooks.json",
                "plugin/plugins/onex/hooks/delegation-runtime.json",
                "plugin/plugins/onex/.claude-plugin/plugin.json",
                ".claude-plugin/marketplace.json",
                "hooks-delegation.json",
            )
        }
        # A source checkout keeps the module as a file directly in src/: a
        # second directory there renames the repo in the contract scanner.
        # Only a checkout (src/ beside the repo's pyproject.toml) reads it; in
        # an installed wheel parents[3] is site-packages, where an index.ts is
        # not ours, so the packaged module is used (OMN-23413 review).
        here = Path(__file__).parents
        asset = (
            here[2]
            / "resources/customer/plugins/onex/hooks/lib/native_delegation_mod.js"
        )
        if here[3].name == "src" and (here[4] / "pyproject.toml").is_file():
            asset = here[3] / "index.ts"
        shutil.copyfile(
            asset,
            owned["plugin/plugins/onex/hooks/lib/native_delegation_mod.js"],
        )
        modules = {"modules": ["./lib/native_delegation_mod.js"]}
        _write(owned["plugin/plugins/onex/hooks/hooks.json"], modules)
        _write(
            owned["plugin/plugins/onex/hooks/delegation-runtime.json"],
            {"python": request.python_bin},
        )
        digest = hashlib.sha256()
        for path in sorted(plugin.rglob("*")):
            if path.is_file() and path.relative_to(plugin).parts[0] in ("hooks", "lib"):
                digest.update(str(path.relative_to(plugin)).encode())
                digest.update(path.read_bytes())
        metadata = owned["plugin/plugins/onex/.claude-plugin/plugin.json"]
        metadata.parent.mkdir(exist_ok=True)
        _write(
            metadata,
            {"name": "onex-delegation", "version": "0.0.1-r" + digest.hexdigest()[:16]},
        )
        market = owned[".claude-plugin/marketplace.json"]
        market.parent.mkdir(exist_ok=True)
        _write(
            market,
            {
                "name": MARKETPLACE,
                "owner": {"name": "OmniNode"},
                "plugins": [
                    {"name": "onex-delegation", "source": "./plugin/plugins/onex"}
                ],
            },
        )
        _write(
            owned["hooks-delegation.json"],
            {"entrypoint": "native", "plugin_id": PLUGIN_ID, "hooks": {}, **modules},
        )

    def _retire(
        self, request: ModelNativeDelegationRequest
    ) -> ModelNativeDelegationResult:
        """Take an owned install out of Claude Code and delete its owned paths.

        "apply" is a plain installer run (OMN-26620 AC102): it also drops rows
        no ownership config lists any more, keeps the exchanges Claude has not
        seen, and deletes the manifest last, so a removal that stops part way
        runs again. Without a manifest it unregisters what this profile holds,
        and keeps a native plugin's files if this profile holds nothing. "dry"
        only says what "apply" would do. "uninstall" and "pause" need the
        manifest and keep it; a pause of a command-row install keeps its files
        and history helper. The delegation store is never an owned path.
        """
        root, settings, mode = (
            request.install_root,
            request.claude_settings,
            request.argument,
        )
        if mode not in ("apply", "dry", "pause", "uninstall"):
            raise ValueError(f"unknown retire mode: {mode!r}")
        manifest = root / "rollback-manifest.json"
        rows = settings.is_file() and f"{root}/" in settings.read_text("utf-8")
        if mode == "dry":
            found = manifest.is_file() or rows
            said = f"would remove the earlier delegation install in {root}"
            return ModelNativeDelegationResult(
                native=False,
                output=f"[DRY ] {said if found else 'nothing to remove'}",
            )
        # A plain --apply hands delegation to the onex plugin: the old hook
        # and plugin go only once that plugin is in place (review finding 1).
        if (
            mode == "apply"
            and (
                manifest.is_file()
                or rows
                or any((root / name).exists() for name in RUN_OWNED_PATHS)
            )
            and not _customer_plugin_on(settings)
        ):
            raise SystemExit(NOT_ON)
        said_lines: list[str] = []
        native = False
        if mode != "apply" or manifest.is_file():
            # The registrations go first; _remove refuses another Claude profile.
            native = self._remove(request)
            if not native:
                said_lines.append(_classic_rollback(manifest, mode == "pause"))
        elif any((root / name).exists() for name in RUN_OWNED_PATHS):
            native = self._unregister(root, settings)
            marker = _read(root / "hooks-delegation.json")
            if not native and marker.get("entrypoint") == "native":
                return ModelNativeDelegationResult(
                    native=False,
                    output=f"[WARN] {root} holds a delegation plugin with no rollback "
                    "manifest, and this Claude profile does not register it; its "
                    "files are kept. Re-run with the CLAUDE_CONFIG_DIR that does.",
                )
        if mode == "pause" and not native:
            said_lines.append("delegation paused; pending-history hook retained")
            said_lines.append(_waiting_notice())
        else:
            if mode == "apply" and settings.is_file():
                _drop_leftover_rows(root, settings)
            for name in RUN_OWNED_PATHS:
                _delete(root / name)
            if mode == "apply":
                manifest.unlink(missing_ok=True)
                # The old hook is gone, so nothing writes the old folder now.
                if moved := _move_old_prompt_history():
                    said_lines.append(
                        f"moved the unseen delegated exchanges of {moved} session(s)"
                    )
            said_lines.append(
                "no delegation plugin or hook rows remain; "
                f"{root / 'delegation.sqlite'} is kept"
            )
            if mode == "pause":
                said_lines.append(_waiting_notice())
        return ModelNativeDelegationResult(
            native=native, output="\n".join(line for line in said_lines if line)
        )

    def _remove(self, request: ModelNativeDelegationRequest) -> bool:
        root, settings = request.install_root, request.claude_settings
        manifest = _read(root / "rollback-manifest.json")
        profile = manifest.get("claude_settings")
        if not isinstance(profile, str) or not profile:
            raise ValueError(
                "Rollback manifest is missing its Claude profile; refusing uninstall."
            )
        if Path(profile).resolve() != settings.resolve():
            raise ValueError(
                "Delegation belongs to another Claude profile; refusing uninstall."
            )
        if (
            manifest.get("entrypoint") != "native"
            and _read(root / "hooks-delegation.json").get("entrypoint") != "native"
        ):
            return False
        self._unregister(root, settings)
        # An answer handed over in parts is not whole in the transcript, so only
        # an uninstall asked for by name removes what waits (OMN-28677).
        if request.argument == "uninstall":
            _clear_pending_prompt_history()
        return True

    def _unregister(self, root: Path, settings: Path) -> bool:
        """Take this install's plugin and marketplace out of one Claude profile.

        Returns whether the profile held either; refuses another source's.
        """
        registry = _read(settings.parent / "plugins/installed_plugins.json").get(
            "plugins", {}
        )
        rows = [
            row for row in registry.get(PLUGIN_ID, []) if row.get("scope") == "user"
        ]
        if len(rows) > 1 or any(
            name != PLUGIN_ID
            and name.endswith("@" + MARKETPLACE)
            and any(row.get("scope") == "user" for row in entries)
            for name, entries in registry.items()
        ):
            raise ValueError(
                "The delegation marketplace has unexpected registrations; preserve them before removal."
            )
        known = _read(settings.parent / "plugins/known_marketplaces.json").get(
            MARKETPLACE
        )
        declared = _read(settings).get("extraKnownMarketplaces", {}).get(MARKETPLACE)
        for entry in (known, declared):
            if entry is not None:
                source = entry.get("source", {})
                if (
                    source.get("source") != "directory"
                    or Path(source.get("path", "")).resolve() != root.resolve()
                ):
                    raise ValueError(
                        "The delegation marketplace belongs to another source; refusing removal."
                    )
        if rows:
            _vendor("uninstall", PLUGIN_ID, "--scope", "user", "--json")
        if known is not None or declared is not None:
            _vendor("marketplace", "remove", MARKETPLACE)
        return bool(rows) or known is not None or declared is not None
