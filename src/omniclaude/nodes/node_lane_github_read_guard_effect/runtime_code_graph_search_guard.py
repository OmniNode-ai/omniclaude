# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Process entry of the code graph search guard: ``python -m`` this module (OMN-26202).

Exit codes: 0 allow, 2 refuse (the block JSON on stdout), 1 a call it cannot judge -- an
unreadable payload, or an overlay value that is missing (named on stderr; no mode is assumed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import ValidationError

from omniclaude.nodes.node_lane_github_read_guard_effect.container.container_search_guard import (
    build_search_guard,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_reason import (
    EnumSearchGuardReason,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_verdict import (
    EnumSearchGuardVerdict,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_graph_answer import (
    ModelGraphAnswer,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_candidate import (
    ModelSearchCandidate,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_decision import (
    ModelSearchGuardDecision,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_request import (
    ModelSearchGuardRequest,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.models.model_search_guard_settings import (
    ModelSearchGuardSettings,
)

OVERLAY_ROOTS_ENV = "ONEX_SKILL_OVERLAY_ROOTS"
OVERLAY_BLOCK = "code_graph_search_guard"
EVENT_LOG = "hooks/logs/code-graph-search-guard.jsonl"
#: A Bash command with none of these is not a search: nothing is loaded or counted.
_SEARCH_WORD = re.compile(r"(?<![\w-])(grep|egrep|fgrep|rg|find|ls\s+-\w*R)(?![\w-])")


class SearchGuardOverlayRefusedError(RuntimeError):
    """An overlay value the guard needs is missing or invalid."""


def load_settings(environ: Mapping[str, str]) -> ModelSearchGuardSettings:
    relative = Path(__file__).resolve().parent.name + "/overlay.yaml"
    for root in environ.get(OVERLAY_ROOTS_ENV, "").split(os.pathsep):
        overlay = Path(root) / relative
        if not root or not overlay.is_file():
            continue
        document = yaml.safe_load(overlay.read_text(encoding="utf-8"))
        block = document.get(OVERLAY_BLOCK) if isinstance(document, dict) else None
        if block is None:
            continue
        try:
            return ModelSearchGuardSettings.model_validate(block)
        except ValidationError as exc:
            fields = ", ".join(str(e["loc"][0]) for e in exc.errors() if e["loc"])
            raise SearchGuardOverlayRefusedError(
                f"{overlay}: {OVERLAY_BLOCK} is missing or invalid at: {fields}"
            ) from None
    raise SearchGuardOverlayRefusedError(
        f"no {relative} with a {OVERLAY_BLOCK} block under ${OVERLAY_ROOTS_ENV}"
    )


def _git_commit(checkout: str, revision: str, bound: float) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        ["git", "-C", checkout, "rev-parse", "--verify", "--quiet", revision],
        capture_output=True,
        text=True,
        timeout=bound,
        env=env,
        check=False,
    )
    return done.stdout.strip()


class SubprocessCodeGraphProbe:
    """Asks omnimarket's lookup verb in its own interpreter, within the bound."""

    def __init__(self, registry_root: str) -> None:
        self._python = Path(registry_root) / "omnimarket/.venv/bin/python"

    def ask(
        self, candidate: ModelSearchCandidate, timeout_seconds: float
    ) -> ModelGraphAnswer:
        argv = [
            str(self._python),
            "-m",
            "omnimarket.nodes.node_code_graph_effect",
            "lookup",
            "--question",
            candidate.question,
            "--repo",
            candidate.repo,
        ]
        if candidate.flag:
            argv += [candidate.flag, candidate.value]
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        try:
            done = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return ModelGraphAnswer(status="timeout")
        except OSError:
            return ModelGraphAnswer(status="failed")
        for line in done.stdout.splitlines():
            if not line.startswith("LOOKUP "):
                continue
            cells = dict(c.split("=", 1) for c in line.split()[1:] if "=" in c)
            answered = cells.get("answered_from", "none")
            commits = (
                _git_commit(candidate.checkout, "HEAD", timeout_seconds),
                _git_commit(
                    candidate.checkout, "refs/remotes/origin/HEAD", timeout_seconds
                ),
            )
            return ModelGraphAnswer(
                status=cells.get("status", "failed"),
                answered_from="" if answered == "none" else answered,
                checkout_commits=tuple(c for c in commits if c),
            )
        return ModelGraphAnswer(status="failed")


def record(
    environ: Mapping[str, str],
    tool_name: str,
    decision: ModelSearchGuardDecision,
    mode: str,
) -> None:
    """Exactly one counted event per decision; a log that cannot be written says so."""
    state = environ.get("ONEX_STATE_DIR") or (
        f"{environ['OMNI_HOME']}/.onex_state" if environ.get("OMNI_HOME") else ""
    )
    if not state:
        sys.stderr.write("code graph search guard: no state directory for the event\n")
        return
    row = {
        "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tool": tool_name,
        "mode": mode,
        "verdict": decision.verdict.value,
        "reason": decision.reason.value,
        "graph_command": decision.graph_command,
    }
    try:
        path = Path(state) / EVENT_LOG
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")
    except OSError as exc:
        sys.stderr.write(f"code graph search guard: event not written ({exc})\n")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Code graph search guard (OMN-26202)")
    parser.add_argument("--cwd", default="")
    parser.add_argument("--mode", default="full", help="omniclaude_mode of the session")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.mode == "lite":
        return 0
    try:
        payload = json.loads(sys.stdin.read())
        tool_input = dict(payload.get("tool_input") or {})
    except (ValueError, TypeError, AttributeError) as exc:
        sys.stderr.write(f"code graph search guard: unreadable hook payload ({exc})\n")
        return 1
    environ = dict(os.environ)
    tool_name = _text(payload.get("tool_name"))
    command = _text(tool_input.get("command"))
    if tool_name == "Bash" and not _SEARCH_WORD.search(command):
        return 0
    try:
        settings = load_settings(environ)
    except (SearchGuardOverlayRefusedError, OSError, yaml.YAMLError) as exc:
        record(
            environ,
            tool_name,
            ModelSearchGuardDecision(
                verdict=EnumSearchGuardVerdict.CONFIG_REFUSED,
                reason=EnumSearchGuardReason.OVERLAY_VALUE_MISSING,
            ),
            "",
        )
        sys.stderr.write(f"code graph search guard refused to judge: {exc}\n")
        return 1
    registry_root = environ.get("OMNI_HOME", "")
    request = ModelSearchGuardRequest(
        tool_name=tool_name,
        pattern=_text(tool_input.get("pattern")),
        path=_text(tool_input.get("path")),
        glob=_text(tool_input.get("glob")) or _text(tool_input.get("type")),
        command=command,
        cwd=_text(payload.get("cwd")) or args.cwd or os.getcwd(),
        registry_root=registry_root,
        settings=settings,
    )
    handler = build_search_guard()
    decision = handler.handle(request)
    if decision.candidate is not None:
        answer = SubprocessCodeGraphProbe(registry_root).ask(
            decision.candidate, settings.lookup_timeout_seconds
        )
        decision = handler.handle(request.model_copy(update={"answer": answer}))
    if decision.reason is not EnumSearchGuardReason.NOT_A_SEARCH:
        record(environ, tool_name, decision, settings.mode.value)
    if decision.verdict is EnumSearchGuardVerdict.REFUSE:
        sys.stdout.write(
            json.dumps({"decision": "block", "reason": decision.message}) + "\n"
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
