# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The one agent the background-agent hooks let through without a model or a ROUTE line.

OMN-26996. The built-in ``web-fetch`` agent (``Agent`` tool, ``subagent_type``
``"web-fetch"``) is how a session that has no direct WebFetch tool reads a page.
Two hooks refused it in one session: the model guard of OMN-17499 (no model, then
a ROUTE line it could not carry) and the main-session ``Agent`` ban of OMN-19763.
Operator, 2026-12-06: "Hooks should not block web fetches from an agent in the
background." The operator's ruling amends the 2026-09-26T15:06:08Z ruling for this
one agent. Every other subagent type stays gated exactly as before.

What the built-in agent is, read from Claude Code 2.1.332
----------------------------------------------------------
* It declares one tool, WebFetch, and 15 turns.
* Its model is ``inherit``: with no model passed it runs on the calling session's
  model. It resolves to ``haiku`` only when the ``tengu_nimble_wren`` flag and a
  further account gate are both on. It exists only when the session has no direct
  WebFetch tool.

The name is not a secret handshake
----------------------------------
A project, user, plugin or managed agent definition may also be named
``web-fetch``, with whatever tools it declares. A name match alone would let that
definition through both hooks. So the exemption holds only when no agent
definition named ``web-fetch`` exists in any location this module can read, and
it is refused when one does or when a location cannot be read.

Claude Code compares agent names after lowercasing and removing white space,
dashes and underscores, so a definition called ``Web_Fetch`` shadows the built-in
too. The scan compares the same way. The dispatch itself is matched on the exact
name ``web-fetch`` only: another spelling is not exempt, which is the safe side.

The stated limit
----------------
The scan reads files. It cannot see an agent supplied by the ``--agents`` flag, by
``--plugin-dir``, by the SDK, or one a plugin's ``agent.spawn`` hook substitutes
for the dispatch. ``STATED_LIMIT`` carries that sentence into every refusal.

Standard library only: the model guard loads this file by path on a fail-closed
enforcement path, where a missing third-party package would refuse every dispatch on
the machine. The user-level main-session Agent ban (OMN-19763) is a separate
operator hook outside this repository and carries its own copy of this scan.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

WEB_FETCH_AGENT: Final[str] = "web-fetch"

_NORMALISED_NAME: Final[str] = "webfetch"

#: Bound on the definition files one scan opens. A tree larger than this is
#: unverifiable, not assumed clean.
_MAX_DEFINITION_FILES: Final[int] = 5000

#: A definition's frontmatter is read from the head of the file only.
_HEAD_BYTES: Final[int] = 8192

_FRONTMATTER_RE: Final[re.Pattern[str]] = re.compile(
    r"\A---[ \t]*\r?\n(.*?)\r?\n---", re.DOTALL
)
_NAME_RE: Final[re.Pattern[str]] = re.compile(r"^name:[ \t]*(.+?)[ \t]*$", re.MULTILINE)

STATED_LIMIT: Final[str] = (
    "The web-fetch exemption checks agent definition files only: it cannot see an "
    "agent supplied by the --agents flag, --plugin-dir, the SDK, or a plugin "
    "agent.spawn hook."
)


def normalise_agent_name(name: str) -> str:
    """The comparison Claude Code makes: lowercase, no white space, dash or underscore."""
    return "".join(
        ch
        for ch in name.lower()
        if not ch.isspace() and ch != "_" and unicodedata.category(ch) != "Pd"
    )


def is_web_fetch_dispatch(tool_input: Mapping[str, object]) -> bool:
    """True when this ``Agent`` input names the web-fetch agent, spelled exactly so."""
    return tool_input.get("subagent_type") == WEB_FETCH_AGENT


@dataclass(frozen=True, slots=True)
class AgentLocations:
    """Where an agent definition named web-fetch could be, as directories or files."""

    paths: tuple[Path, ...]
    #: A location that must be readable but is not, so the scan is incomplete.
    unreadable: tuple[Path, ...] = field(default=())

    @classmethod
    def from_environment(
        cls,
        *,
        cwd: str | None = None,
        home: Path | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> AgentLocations:
        """Every definition location Claude Code reads for a session started in ``cwd``."""
        env = os.environ if environ is None else environ
        home_dir = home if home is not None else Path(env.get("HOME") or Path.home())
        config_dir = Path(env.get("CLAUDE_CONFIG_DIR") or home_dir / ".claude")

        paths: list[Path] = [config_dir / "agents"]
        unreadable: list[Path] = []

        # Project definitions: every ancestor of the working directory, because
        # Claude Code reads the nearest ones and a broader scan only refuses more.
        start = cwd or env.get("CLAUDE_PROJECT_DIR")
        if start:
            for directory in (Path(start), *Path(start).parents):
                paths.append(directory / ".claude" / "agents")

        # Managed (enterprise) definitions.
        paths.append(Path("/Library/Application Support/ClaudeCode/.claude/agents"))
        paths.append(Path("/etc/claude-code/.claude/agents"))

        plugin_root = env.get("CLAUDE_PLUGIN_ROOT")
        if plugin_root:
            paths.extend(_plugin_agent_paths(Path(plugin_root)))

        installed = config_dir / "plugins" / "installed_plugins.json"
        plugin_roots, installed_ok = _installed_plugin_roots(installed)
        if installed_ok:
            for root in plugin_roots:
                paths.extend(_plugin_agent_paths(root))
        else:
            # No readable install list: scan every cached plugin version instead.
            cache = config_dir / "plugins" / "cache"
            if cache.is_dir():
                for root in sorted(cache.glob("*/*/*")):
                    paths.extend(_plugin_agent_paths(root))
            if installed.exists():
                unreadable.append(installed)

        return cls(paths=tuple(dict.fromkeys(paths)), unreadable=tuple(unreadable))


def _installed_plugin_roots(installed: Path) -> tuple[list[Path], bool]:
    """Install paths named by ``installed_plugins.json``, and whether it was readable."""
    try:
        data = json.loads(installed.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], False
    except (OSError, ValueError):
        return [], False
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return [], False
    roots: list[Path] = []
    for entries in plugins.values():
        if not isinstance(entries, list):
            return [], False
        for entry in entries:
            install_path = entry.get("installPath") if isinstance(entry, dict) else None
            if isinstance(install_path, str) and install_path:
                roots.append(Path(install_path))
    return roots, True


def _plugin_agent_paths(root: Path) -> list[Path]:
    """A plugin's ``agents`` directory plus any path its manifest names for agents."""
    paths = [root / "agents"]
    try:
        manifest = json.loads(
            (root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return paths
    declared = manifest.get("agents") if isinstance(manifest, dict) else None
    entries = [declared] if isinstance(declared, str) else declared
    if isinstance(entries, list):
        paths.extend(root / entry for entry in entries if isinstance(entry, str))
    return paths


def model_problem(declared: object, allowlist: frozenset[str]) -> str | None:
    """Why a model passed to the web-fetch agent is refused, or ``None`` when it is fine.

    No model is fine: the agent inherits the caller's. A model that is named must
    still be on the allowlist.
    """
    if declared is None or (isinstance(declared, str) and not declared.strip()):
        return None
    if isinstance(declared, str) and declared.strip() in allowlist:
        return None
    shown = declared.strip() if isinstance(declared, str) else repr(declared)
    return (
        f"the web-fetch agent names model {shown!r}, which is not an allowed "
        f"background model (allowed: {', '.join(sorted(allowlist))}); omit the "
        "model to run it on the caller's, or name an allowed one"
    )


@dataclass(frozen=True, slots=True)
class Verdict:
    """Whether the web-fetch exemption holds for one dispatch."""

    exempt: bool
    reason: str = ""


def _walk_definitions(location: Path, problems: list[str]) -> Iterator[Path]:
    if location.is_file():
        if location.suffix == ".md":
            yield location
        return
    if not location.is_dir():
        return

    def onerror(error: OSError) -> None:
        problems.append(f"{error.filename or location}: {error.strerror or error}")

    for directory, _names, files in os.walk(
        location, onerror=onerror, followlinks=True
    ):
        for name in sorted(files):
            if name.endswith(".md"):
                yield Path(directory) / name


def _declared_name(path: Path) -> str | None:
    with path.open("rb") as handle:
        head = handle.read(_HEAD_BYTES).decode("utf-8", errors="replace")
    frontmatter = _FRONTMATTER_RE.match(head)
    if frontmatter is None:
        return None
    found = _NAME_RE.search(frontmatter.group(1))
    if found is None:
        return None
    return found.group(1).strip().strip("\"'")


def scan_for_shadowing_definitions(
    locations: AgentLocations,
) -> tuple[list[str], list[str]]:
    """``(definitions named web-fetch, locations that could not be read)``."""
    shadows: list[str] = []
    problems: list[str] = [f"{path}: unreadable" for path in locations.unreadable]
    opened = 0
    for location in locations.paths:
        for definition in _walk_definitions(location, problems):
            opened += 1
            if opened > _MAX_DEFINITION_FILES:
                problems.append(
                    f"more than {_MAX_DEFINITION_FILES} agent definition files"
                )
                return shadows, problems
            if normalise_agent_name(definition.stem) == _NORMALISED_NAME:
                shadows.append(str(definition))
                continue
            try:
                declared = _declared_name(definition)
            except OSError as exc:
                problems.append(f"{definition}: {exc.strerror or exc}")
                continue
            if (
                declared is not None
                and normalise_agent_name(declared) == _NORMALISED_NAME
            ):
                shadows.append(str(definition))
    return shadows, problems


def assess(
    tool_input: Mapping[str, object],
    *,
    cwd: str | None = None,
    locations: AgentLocations | None = None,
) -> Verdict | None:
    """The exemption's verdict for one ``Agent`` input, or ``None`` when it is not web-fetch.

    ``None`` means this module has no opinion: the caller applies its ordinary
    rules. A ``Verdict`` with ``exempt=False`` means the name matched but a
    definition named web-fetch exists (or a location could not be read), so the
    name is not proof of the built-in agent and the ordinary rules apply too.
    """
    if not is_web_fetch_dispatch(tool_input):
        return None
    where = (
        locations if locations is not None else AgentLocations.from_environment(cwd=cwd)
    )
    shadows, problems = scan_for_shadowing_definitions(where)
    if shadows:
        return Verdict(
            exempt=False,
            reason=(
                "the web-fetch exemption does not apply: an agent definition named "
                f"web-fetch exists ({', '.join(shadows)}), so the name may not be the "
                "built-in agent and it may declare other tools (OMN-26996). "
                + STATED_LIMIT
            ),
        )
    if problems:
        return Verdict(
            exempt=False,
            reason=(
                "the web-fetch exemption does not apply: the agent definition "
                f"locations could not all be read ({'; '.join(problems)}), so a "
                "definition named web-fetch cannot be ruled out (OMN-26996). "
                + STATED_LIMIT
            ),
        )
    return Verdict(exempt=True)


def decide(
    tool_input: Mapping[str, object],
    allowlist: frozenset[str],
    cwd: object = None,
    locations: AgentLocations | None = None,
) -> tuple[bool, str]:
    """What the model guard does with one ``Agent`` input: ``(exempt, text)``.

    * ``(False, "")``: not a web-fetch dispatch; the ordinary rules apply unchanged.
    * ``(False, note)``: a web-fetch dispatch the exemption refused (a definition of
      that name exists, or a location was unreadable); the ordinary rules apply and
      any refusal carries ``note``.
    * ``(True, "")``: the built-in agent, with no model or an allowed one; pass it.
    * ``(True, problem)``: the built-in agent with a model that is not allowed; refuse
      it with ``problem`` alone.
    """
    verdict = assess(
        tool_input, cwd=cwd if isinstance(cwd, str) else None, locations=locations
    )
    if verdict is None:
        return False, ""
    if not verdict.exempt:
        return False, f". Note: {verdict.reason}"
    return True, model_problem(tool_input.get("model"), allowlist) or ""
