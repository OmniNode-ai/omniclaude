# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""What a fetch-family git call reads and cuts (OMN-20495, OMN-18984).

The remote-reading helpers of the lane git-fetch arm, moved out of the admission
handler, and the history-cut refusal: a clone's history boundary
(``.git/shallow``) belongs to the clone, not to the worktree that wrote it, so
one depth fetch in a worktree cuts every other worktree of that clone. The
history-cut vocabulary is declared in ``git_admission_policy.json``. The worktree
guard keeps its own copy of the two clone helpers: the built plugin tree carries no
``src``, and the clone it reads there may not hold this module yet.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from omniclaude.nodes.node_git_effect.models.model_git_history_cut_request import (
        ModelGitHistoryCutRequest,
    )

_POLICY_PATH: Final[Path] = (
    Path(__file__).resolve().parents[1] / "git_admission_policy.json"
)
# `git clone` options that take a separate value (git-clone(1), git 2.50).
CLONE_VALUED_OPTIONS: Final[frozenset[str]] = frozenset(
    {
        "-o",
        "--origin",
        "-b",
        "--branch",
        "-u",
        "--upload-pack",
        "--reference",
        "--reference-if-able",
        "--separate-git-dir",
        "--depth",
        "--shallow-since",
        "--shallow-exclude",
        "-c",
        "--config",
        "--template",
        "-j",
        "--jobs",
        "--filter",
        "--server-option",
        "--bundle-uri",
        "--ref-format",
        "--revision",
    }
)
# The shortest abbreviation that names one of the declared options: `--dep`.
_MIN_ABBREVIATION: Final[int] = 5


def clone_default_name(url: str) -> str | None:
    """The directory name ``git clone <url>`` creates when given none."""
    name = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    if name.endswith(".git"):
        name = name[: -len(".git")]
    return name or None


_FETCH_VALUE_FLAGS: Final[dict[str, frozenset[str]]] = {
    "fetch": frozenset(
        {
            "--depth",
            "--deepen",
            "--shallow-since",
            "--shallow-exclude",
            "--refmap",
            "-o",
            "--server-option",
            "--upload-pack",
            "--negotiation-tip",
            "-j",
            "--jobs",
            "--recurse-submodules-default",
            "--filter",
            "--submodule-prefix",
        }
    ),
    "pull": frozenset(
        {
            "--depth",
            "--deepen",
            "--shallow-since",
            "--shallow-exclude",
            "-o",
            "--server-option",
            "--upload-pack",
            "--negotiation-tip",
            "-j",
            "--jobs",
            "-s",
            "--strategy",
            "-X",
            "--strategy-option",
            "--cleanup",
        }
    ),
    "ls-remote": frozenset({"--upload-pack", "-o", "--server-option", "--sort"}),
    "remote": frozenset(),
}
_SCP_LIKE: Final[re.Pattern[str]] = re.compile(r"^(?:[^@/\s]+@)?([^:/\s]+):(?!//)")
_URL_HOST: Final[re.Pattern[str]] = re.compile(
    r"^[a-z][a-z0-9+.-]*://(?:[^@/\s]+@)?([^:/\s]+)", re.I
)
_CONFIG_SECTION: Final[re.Pattern[str]] = re.compile(
    r'^\[\s*([A-Za-z0-9.-]+)(?:\s+"((?:[^"\\]|\\.)*)")?\s*\]\s*$'
)
_GITHUB_SLUG: Final[re.Pattern[str]] = re.compile(
    r"github\.com[:/]+([^/\s:]+)/([^/\s]+?)(?:\.git)?/*$", re.I
)


def _git_common_dir(start: Path) -> tuple[Path, Path | None] | None:
    """(common dir, this worktree's own git dir) of the repo holding ``start``."""
    current = start
    for _ in range(64):
        marker = current / ".git"
        if marker.is_dir():
            return marker, marker
        if marker.is_file():
            text = marker.read_text(encoding="utf-8", errors="replace").strip()
            if not text.startswith("gitdir:"):
                return None
            gitdir = Path(text[len("gitdir:") :].strip())
            if not gitdir.is_absolute():
                gitdir = (current / gitdir).resolve()
            commondir = gitdir / "commondir"
            if commondir.is_file():
                rel = Path(commondir.read_text(encoding="utf-8").strip())
                return (rel if rel.is_absolute() else (gitdir / rel).resolve()), gitdir
            return gitdir, gitdir
        if (current / "HEAD").is_file() and (current / "objects").is_dir():
            return current, None  # a bare repository
        if current.parent == current:
            return None
        current = current.parent
    return None


@dataclass
class _RemoteConfig:
    sections: dict[tuple[str, str], dict[str, list[str]]]
    head_branch: str | None
    where: Path

    def remotes(self) -> list[str]:
        return [sub for (sec, sub) in self.sections if sec == "remote" and sub]

    def url(self, name: str) -> str | None:
        values = self.sections.get(("remote", name), {}).get("url")
        return values[-1] if values else None

    def group(self, name: str) -> list[str] | None:
        values = self.sections.get(("remotes", ""), {}).get(name.lower())
        return [n for v in values for n in v.split()] if values else None

    def default_remote(self) -> str:
        if self.head_branch:
            values = self.sections.get(("branch", self.head_branch), {}).get("remote")
            if values and values[-1] and values[-1] != ".":
                return values[-1]
        return "origin"


def _read_remote_config(directory: Path) -> _RemoteConfig | None:
    """The remotes of the repository holding ``directory``, read from disk."""
    found = _git_common_dir(directory)
    if found is None:
        return None
    common, own = found
    sections: dict[tuple[str, str], dict[str, list[str]]] = {}
    current: dict[str, list[str]] | None = None
    text = (common / "config").read_text(encoding="utf-8", errors="replace")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        match = _CONFIG_SECTION.match(line)
        if match:
            current = sections.setdefault(
                (match.group(1).lower(), match.group(2) or ""), {}
            )
            continue
        if current is None or "=" not in line:
            continue
        name, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] == '"':
            value = value[1:-1]
        current.setdefault(name.strip().lower(), []).append(value)
    head_branch = None
    try:
        head = ((own or common) / "HEAD").read_text(encoding="utf-8").strip()
    except OSError:
        head = ""
    if head.startswith("ref: refs/heads/"):
        head_branch = head[len("ref: refs/heads/") :]
    return _RemoteConfig(sections=sections, head_branch=head_branch, where=common)


def _remote_host(url: str) -> str | None:
    match = _URL_HOST.match(url)
    if match:
        return match.group(1).lower()
    if "://" in url or url.startswith(("/", ".", "~")):
        return None
    match = _SCP_LIKE.match(url)
    return match.group(1).lower() if match else None


def _names_a_location(word: str) -> bool:
    return (
        "://" in word
        or word.startswith(("/", ".", "~"))
        or _SCP_LIKE.match(word) is not None
    )


def _fetch_operands(subcommand: str, args: list[str]) -> tuple[list[str], bool]:
    """(remote words named, reads every remote) for one fetch-family call."""
    value_flags = _FETCH_VALUE_FLAGS.get(subcommand.split(maxsplit=1)[0], frozenset())
    positionals: list[str] = []
    every = multiple = skip = after_dashdash = False
    for arg in args:
        if skip:
            skip = False
            continue
        if not after_dashdash and arg == "--":
            after_dashdash = True
            continue
        if not after_dashdash and arg.startswith("-") and arg != "-":
            name = arg.split("=", 1)[0]
            if name == "--all":
                every = True
            elif name == "--multiple":
                multiple = True
            elif name in value_flags and "=" not in arg:
                skip = True
            continue
        positionals.append(arg)
    if subcommand == "remote update":
        return positionals, not positionals
    if every:
        return [], True
    if multiple:
        return positionals, False
    return positionals[:1], False


def _fetch_refusal_text(
    ticket: str,
    clone_sync_engine: str,
    gate_bit_name: str,
    verb: str,
    repo: str,
    detail: str,
    branch: str | None,
) -> str:
    refresh = f"python3 {clone_sync_engine} refresh {repo or '<owner>/<repo>'} --wait"
    if branch:
        refresh += f" --branch {branch}"
    return (
        f"BLOCKED ({ticket}): `git {verb}` against GitHub from a lane. "
        f"{detail}origin refs here are shared with the canonical clone and kept "
        "current by canonical-clone-sync (merge-triggered + 3-min); use "
        f"origin/<branch> as is, or run `{refresh}`. git push and non-GitHub "
        f"remotes are not gated. To disable this guard: onex hooks disable "
        f"{gate_bit_name}"
    )


def _branch_hint(subcommand: str, args: list[str], named: int) -> str | None:
    if subcommand not in ("fetch", "pull") or not named:
        return None
    positionals = [a for a in args if not a.startswith("-")]
    for spec in positionals[named:]:
        src = spec.lstrip("+").split(":", 1)[0].removeprefix("refs/heads/")
        if src and not src.startswith("refs/"):
            return src
    return None


def _github_slug(url: str) -> str:
    """``<owner>/<repo>`` of a GitHub URL, or an empty string."""
    match = _GITHUB_SLUG.search(url.strip())
    return f"{match.group(1)}/{match.group(2)}" if match else ""


def _history_cutting_option(args: Iterable[str], declared: Iterable[str]) -> str:
    """The first argument that cuts history, as typed, or an empty string.

    git accepts an unambiguous prefix of a long option, so ``--dep=1`` counts.
    """
    for arg in args:
        if arg == "--":
            break
        name = arg.split("=", 1)[0]
        if len(name) >= _MIN_ABBREVIATION and any(
            flag.startswith(name) for flag in declared
        ):
            return arg
    return ""


def _clone_operands(args: Iterable[str | None]) -> list[str | None]:
    """The repository and, when given, the directory of one ``git clone``."""
    operands: list[str | None] = []
    skip = options_done = False
    for arg in args:
        if skip:
            skip = False
        elif arg is None:
            operands.append(None)
        elif not options_done and arg == "--":
            options_done = True
        elif not options_done and arg.startswith("-") and arg != "-":
            skip = arg in CLONE_VALUED_OPTIONS
        else:
            operands.append(arg)
    return operands


def _is_shared_clone(
    common_dir: Path,
    registry_root: Path | None,
    bare_clone_parents: list[str],
    registry_markers: list[str],
) -> bool:
    """Is the repository with this git common directory one many lanes share?

    The registry root, a clone directly in it or beside it, and a bare clone
    under a declared parent. With no registry root in the environment the
    registry markers stand in.
    """
    common = common_dir.resolve()
    clone = common.parent if common.name == ".git" else common
    if any(parent in f"{clone}/" for parent in bare_clone_parents):
        return True
    if registry_root is None:
        return any(
            all((root / marker).exists() for marker in registry_markers)
            for root in (clone, clone.parent)
        )
    root = registry_root.resolve()
    return clone == root or clone.parent in (root, root.parent)


class HandlerGitFetchFamily:
    """Judge one fetch, pull, ls-remote or clone call of a lane."""

    git_common_dir = staticmethod(_git_common_dir)
    read_remote_config = staticmethod(_read_remote_config)
    remote_host = staticmethod(_remote_host)
    names_a_location = staticmethod(_names_a_location)
    fetch_operands = staticmethod(_fetch_operands)
    refusal_text = staticmethod(_fetch_refusal_text)
    branch_hint = staticmethod(_branch_hint)
    github_slug = staticmethod(_github_slug)

    @staticmethod
    def handle(request: ModelGitHistoryCutRequest) -> str:
        """The refusal for a history cut in a shared clone, or an empty string.

        The call is refused when git runs in, or clones into, a shared clone or
        one of its worktrees. A fetch or pull whose repository cannot be told is
        refused too.
        """
        policy = json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
        if request.subcommand not in policy["history_cut_subcommands"]:
            return ""
        option = _history_cutting_option(request.args, policy["history_cut_options"])
        if not option or not request.lane:
            return ""

        def refuse(where: str) -> str:
            return (
                f"BLOCKED ({policy['history_cut_ticket']}): "
                f"`git {request.subcommand} {option}` cuts history in a shared "
                f"clone ({where}). The boundary is written to the clone, so every "
                "worktree of it loses its history. Leave the option out, or run it "
                "in a clone of your own outside the registry. To disable this "
                f"guard: onex hooks disable {request.gate_bit_name}"
            )

        target = request.target
        places: list[Path] = [] if target is None else [target]
        unknown = target is None or request.relocated
        for git_dir in request.git_dirs:
            if git_dir is None:
                unknown = True
            else:
                places.append((target or request.effective_cwd) / git_dir)
        if request.subcommand == "clone":
            operands = _clone_operands(request.expanded_args)
            name = operands[1] if len(operands) > 1 else None
            if len(operands) == 1 and operands[0] is not None:
                name = clone_default_name(operands[0])
            if name is not None and target is not None:
                places.append(target / name)
        elif unknown:
            return refuse("its directory could not be resolved")
        for place in places:
            found = _git_common_dir(place)
            if found is not None and _is_shared_clone(
                found[0],
                request.registry_root,
                policy["history_cut_bare_clone_parents"],
                policy["registry_root_markers"],
            ):
                return refuse(str(found[0]))
        return ""
