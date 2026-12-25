#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Plugin version gate and post-merge bump [OMN-20710, port of OMN-20497].

Covers the dev plugin (plugins/onex) and the customer plugin
(plugins/onex-delegate, listed in the root marketplace; OMN-16913).

PRs no longer bump the onex version: the post-merge plugin-version-bump workflow
raises plugin.json and its marketplace entries together in one bot PR. This gate
refuses only a changed version that is broken or lowered from its merge-base
value, and marketplace versions that disagree with the plugin manifest.

OMN-16913 originally required every shipped plugin change to raise the version
because the Claude Code plugin cache is version-keyed. That per-PR rule made
concurrent PRs race for the same next version; the post-merge bump preserves cache
updates without those races. Tests and bytecode remain exempt from the bump.

``--require-bump`` also refuses shipped changes whose version did not rise; the
post-merge workflow passes it, the per-PR gate does not.

The comparison uses the working tree, including staged and unstaged edits.
``--bump-to-base`` raises stale versions for shipped changes since the merge base
with the last version-setting commit, changing only the version value bytes.

Exit codes: 0 clean, 1 finding, 2 the gate could not run (never a pass).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

PLUGIN_DIR = "plugins/onex/"
PLUGIN_NAME = "onex"  # Both plugins' marketplace entries carry this name.
#: plugin key -> (plugin directory, glob of the marketplaces that pin its version)
PLUGINS = {
    "onex": (PLUGIN_DIR, "plugins/*-marketplace/.claude-plugin/marketplace.json"),
    "onex-delegate": ("plugins/onex-delegate/", ".claude-plugin/marketplace.json"),
}
VERSION_VALUE_RE = re.compile(r'"version"\s*:\s*"([^"\\]*)"')
_VERSION_FIX = (
    "PRs no longer bump the version; the post-merge plugin-version-bump workflow "
    "does (OMN-20710). Put dev's value back in both files (plugin.json and the "
    "onex marketplace entry)."
)


class GateError(RuntimeError):
    """The gate could not decide; the caller must treat this as a refusal."""


@dataclass(frozen=True)
class Finding:
    kind: str
    detail: str


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise GateError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _merge_base(repo: Path, base: str) -> str:
    _git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}")
    return _git(repo, "merge-base", base, "HEAD").strip()


def _key(version: object) -> tuple[int, ...] | None:
    """The numeric ordering key, or None for anything but dotted integers."""
    try:
        return tuple(int(part) for part in str(version).split("."))
    except ValueError:
        return None


def _read_text(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise GateError(f"{path} is unreadable") from exc


def _json_at(repo: Path, commit: str, path: str) -> str | None:
    if not _git(repo, "ls-tree", "--name-only", commit, "--", path).strip():
        return None
    return _git(repo, "show", f"{commit}:{path}")


def _version(text: str, entry_name: str | None, source: str) -> object:
    """A manifest's own version, or its named marketplace entry's."""
    try:
        data = json.loads(text)
        if entry_name is None:
            version = data["version"]
            if not isinstance(version, str):
                raise GateError(f"{source} version is not a string")
            return version
        return next(e for e in data["plugins"] if e.get("name") == entry_name).get(
            "version"
        )
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration) as exc:
        raise GateError(f"{source} has no readable version") from exc


def _selected(repo: Path, key: str | None, merge_base: str | None) -> list[str]:
    """The dev plugin is required; another is skipped when its manifest exists
    neither in the working tree nor at the merge base."""
    selected = []
    for name, (root, _) in PLUGINS.items():
        manifest = f"{root}.claude-plugin/plugin.json"
        present = (repo / manifest).is_file() or (
            merge_base is not None and _json_at(repo, merge_base, manifest)
        )
        if key in (None, name) and (root == PLUGIN_DIR or present):
            selected.append(name)
    return selected


def _files(repo: Path, name: str) -> list[tuple[str, str | None]]:
    """(path, marketplace entry name) for each file that states the version."""
    root, pattern = PLUGINS[name]
    markets = [m.relative_to(repo).as_posix() for m in sorted(repo.glob(pattern))]
    if not markets:
        raise GateError(f"no marketplace manifest matches {pattern}")
    return [(f"{root}.claude-plugin/plugin.json", None)] + [
        (market, PLUGIN_NAME) for market in markets
    ]


def _shipped_changed(repo: Path, merge_base: str, name: str) -> bool:
    root = PLUGINS[name][0]
    changed = _git(repo, "diff", "--name-only", merge_base).splitlines()
    changed += _git(repo, "ls-files", "--others", "--exclude-standard").splitlines()
    return any(
        path.startswith(root)
        and not path.startswith(f"{root}tests/")
        and not path.endswith(".pyc")
        and not {"__pycache__", ".venv"} & set(path.split("/"))
        for path in changed
    )


def marketplace_skew(repo: Path, key: str | None = None) -> list[Finding]:
    findings = []
    for name in _selected(repo, key, None):
        (manifest, _), *markets = _files(repo, name)
        plugin = _version(_read_text(repo / manifest), None, manifest)
        for market, entry in markets:
            pinned = _version(_read_text(repo / market), entry, market)
            if pinned != plugin:
                detail = f"{market} pins {entry} {pinned} but {manifest} is {plugin}. "
                findings.append(Finding("MARKETPLACE_SKEW", detail + _VERSION_FIX))
    return findings


def check(
    repo: Path, base: str, key: str | None = None, require_bump: bool = False
) -> list[Finding]:
    merge_base = _merge_base(repo, base)
    findings = []
    for name in _selected(repo, key, merge_base):
        path = f"{PLUGINS[name][0]}.claude-plugin/plugin.json"
        current = _version(_read_text(repo / path), None, path)
        text = _json_at(repo, merge_base, path)
        previous = None if text is None else _version(text, None, path)
        current_key, previous_key = _key(current), _key(previous)
        kind = detail = ""
        if current == previous:
            if require_bump and _shipped_changed(repo, merge_base, name):
                kind = "UNBUMPED"
                detail = (
                    f"{path} is still {current} but shipped files under "
                    f"{PLUGINS[name][0]} changed since {base}; installed copies "
                    "never take them."
                )
        elif current_key is None:
            kind = "BROKEN_VERSION"
            detail = (
                f"{path} version {current!r} is not dotted integers. {_VERSION_FIX}"
            )
        elif previous_key is not None and current_key <= previous_key:
            kind = "LOWERED_VERSION"
            detail = (
                f"{path} version {current} is not above {previous} at the "
                f"merge base with {base}. {_VERSION_FIX}"
            )
        if kind:
            findings.append(Finding(kind, detail))
    return findings + marketplace_skew(repo, key)


def _set_version(text: str, data: dict, entry_name: str | None, new: str) -> str | None:
    """Replace one ``"version"`` value in ``text``, leaving every other byte as is. The occurrence
    is the one whose replacement parses to ``data`` with only that version changed (the manifest's
    own, or the named marketplace entry's), so a nested or top-level ``version`` is never taken.
    None when no occurrence qualifies."""
    expected = json.loads(json.dumps(data))
    if entry_name is None:
        expected["version"] = new
    else:
        for entry in expected["plugins"]:
            if isinstance(entry, dict) and entry.get("name") == entry_name:
                entry["version"] = new
                break
    for match in VERSION_VALUE_RE.finditer(text):
        candidate = text[: match.start(1)] + new + text[match.end(1) :]
        try:
            if json.loads(candidate) == expected:
                return candidate
        except json.JSONDecodeError:
            continue
    return None


def bump_to_base(repo: Path, base: str, key: str | None = None) -> list[str]:
    """Bump stale files above their own base versions, preserving all other bytes."""
    merge_base = _merge_base(repo, base)
    edits: dict[Path, str] = {}
    lines = []
    for name in _selected(repo, key, merge_base):
        if not _shipped_changed(repo, merge_base, name):
            continue
        # Each file is compared to its own floor, even if the base files disagree.
        files = []
        for path, entry in _files(repo, name):
            base_text = _json_at(repo, merge_base, path)
            if base_text is None:
                continue
            old = _version(base_text, entry, path)
            floor = _key(old) if isinstance(old, str) else None
            if floor is None:
                raise GateError(
                    f"{path}: base version {old!r} is not dotted integers; "
                    "set the version by hand"
                )
            head = _version(_read_text(repo / path), entry, path)
            files.append((path, entry, old, floor, head))
        # A plugin whose manifest is new since the base has no floor to bump from.
        if not files or files[0][1] is not None:
            continue
        top = max(floor for _, _, _, floor, _ in files)
        above = [_key(head) for *_, floor, head in files if (_key(head) or ()) > floor]
        target_key = max([(*top[:-1], top[-1] + 1), *filter(None, above)])
        target = ".".join(str(n) for n in target_key)
        for path, entry, old, floor, head in files:
            if (_key(head) or ()) > floor:
                continue
            text = _read_text(repo / path)
            edited = _set_version(text, json.loads(text), entry, target)
            if edited is None:
                raise GateError(
                    f"{path}: cannot find the one version value to set to {target!r}"
                )
            edits[repo / path] = edited
            lines.append(f"bumped {path}: {PLUGIN_NAME} {old} -> {target}")
    for file, text in edits.items():
        try:
            file.write_bytes(text.encode("utf-8"))
        except OSError as exc:
            raise GateError(f"{file}: cannot write version") from exc
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--base", default="origin/dev")
    parser.add_argument("--plugin", choices=list(PLUGINS))
    parser.add_argument("--require-bump", action="store_true")
    parser.add_argument(
        "--bump-to-base",
        action="store_true",
        help=(
            "First raise plugin.json and the onex marketplace entries to the next "
            "patch above --base's when shipped files changed since it, print one "
            "line per file changed, then check as usual. The post-merge "
            "plugin-version-bump workflow's engine (OMN-20710)."
        ),
    )
    parser.add_argument(
        "--defer-to-workflow-in-ci",
        action="store_true",
        help=(
            "Exit 0 when running under GitHub Actions. The whole-tree pre-commit "
            "job checks out one commit with no base ref to compare against; the "
            "Plugin Version Bump Gate step of the Refusal Surface CI job is the "
            "blocking verdict there. Local runs are unaffected."
        ),
    )
    args = parser.parse_args(argv)
    if args.defer_to_workflow_in_ci and os.environ.get("GITHUB_ACTIONS") == "true":
        print(
            "plugin-version-bump: deferred to the Plugin Version Bump Gate CI step",
            file=sys.stderr,
        )
        return 0
    try:
        if args.bump_to_base:
            for line in bump_to_base(args.repo_root, args.base, args.plugin):
                print(line)
        findings = check(args.repo_root, args.base, args.plugin, args.require_bump)
    except GateError as exc:
        print(f"plugin-version-bump gate could not run: {exc}", file=sys.stderr)
        return 2
    for finding in findings:
        print(f"{finding.kind}: {finding.detail}", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
