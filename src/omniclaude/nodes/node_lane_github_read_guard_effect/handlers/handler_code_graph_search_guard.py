# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Point a structure-shaped search at the code graph (OMN-26202).

A search is refused (or, in the overlay's counting mode, recorded as would-refuse) only when
the graph holds what it asks for, at a commit the searched checkout is on. Every doubt allows
with its reason: a name the graph does not hold, a stale index, no answer in the bound.
Pure but for file-or-directory tests: the caller asks the graph and passes the answer back.
"""

from __future__ import annotations

import re
import shlex
from pathlib import Path

from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_mode import (
    EnumSearchGuardMode,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_reason import (
    EnumSearchGuardReason as Reason,
)
from omniclaude.nodes.node_lane_github_read_guard_effect.enums.enum_search_guard_verdict import (
    EnumSearchGuardVerdict as Verdict,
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

WORKTREES = "omni_worktrees"
_NON_CODE = re.compile(
    r"(\.|^)(md|txt|ya?ml|json|jsonl|toml|log|csv|sql|lock|ini|cfg|html)\}?$"
)
_NON_CODE_TYPES = frozenset(
    {"md", "markdown", "yaml", "json", "toml", "log", "txt", "sql"}
)
_DEFINITION = re.compile(r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_]\w*)\b")
_FROM_IMPORT = re.compile(r"^from\s+[\w.]+\s+import\s+([A-Za-z_]\w*)$")
_IMPORT = re.compile(r"^import\s+([A-Za-z_][\w.]*)$")
_NODE = re.compile(r"^node_[a-z0-9_]+$")
_HANDLER_FILE = re.compile(r"^(handler_[a-z0-9_]+)\.py$")
_CONTRACT_FILE = "contract.yaml"
_CAMEL = re.compile(
    r"^(?=[A-Za-z0-9]*[a-z])[A-Z][A-Za-z0-9]*[a-z0-9][A-Z][A-Za-z0-9]*$"
)
_SNAKE = re.compile(r"^_?[a-z][a-z0-9]*(?:_[a-z0-9]+)+$")
_SEPARATORS = frozenset({";", "&&", "||", "|", "&", "|&", "(", ")"})
_RG_VALUED = frozenset(
    [
        "-g",
        "-t",
        "-T",
        "-A",
        "-B",
        "-C",
        "-m",
        "-M",
        "--glob",
        "--type",
        "--type-not",
        "--max-count",
        "--context",
    ]
)
_GREP_VALUED = frozenset(["-A", "-B", "-C", "-m", "-d", "-D", "-f"])

Outcome = ModelSearchCandidate | Reason


def _strip(pattern: str) -> str:
    text = pattern.strip()
    text = text.removeprefix("^").removesuffix("$")
    text = text.replace("\\b", "").replace("\\.", ".").replace("\\s+", " ")
    return text.strip()


def _is_non_code(glob: str) -> bool:
    return bool(glob) and bool(_NON_CODE.search(glob))


def question_for(name: str) -> tuple[str, str, str] | None:
    """(question, flag, value) for a structure-shaped pattern or file name, else None."""
    text = _strip(name)
    if match := _DEFINITION.match(text):
        return ("definition", "--symbol", match.group(1))
    if match := _FROM_IMPORT.match(text):
        return ("definition", "--symbol", match.group(1))
    if match := _IMPORT.match(text):
        return ("importers", "--path", f"src/{match.group(1).replace('.', '/')}.py")
    if text == _CONTRACT_FILE:
        return ("handlers", "", "")
    if match := _HANDLER_FILE.match(text):
        parts = match.group(1).split("_")
        return ("definition", "--symbol", "".join(p.capitalize() for p in parts))
    if _NODE.match(text):
        return ("locate", "--target", text)
    if _CAMEL.match(text) or _SNAKE.match(text):
        return ("definition", "--symbol", text)
    return None


def _named_in_glob(pattern: str) -> str:
    """The structure name a glob or find operand asks for: its last literal segment that is one."""
    for segment in reversed([s for s in pattern.split("/") if s]):
        bare = segment.strip("*")
        if question_for(bare):
            return bare
        stem = bare.removesuffix(".py")
        if stem != bare and question_for(stem):
            return stem
    return ""


def _locate_root(
    raw: str, cwd: str, registry_root: str
) -> tuple[Path, str, bool] | None:
    """(checkout, repo, covers a whole repository or more) for a path under the registry."""
    if not registry_root:
        return None
    text = raw.replace("${OMNI_HOME}", registry_root).replace(
        "$OMNI_HOME", registry_root
    )
    target = Path(text or ".").expanduser()
    if not target.is_absolute():
        target = Path(cwd) / target
    home, target = Path(registry_root).resolve(), target.resolve()
    if not target.is_relative_to(home):
        return None
    parts = target.relative_to(home).parts
    if parts[:1] == (WORKTREES,):
        if len(parts) < 3:
            return (target, "", True)
        return (home.joinpath(*parts[:3]), parts[2], len(parts) == 3)
    if not parts:
        return (home, "", True)
    if not (home / parts[0] / ".git").exists():
        return None
    return (home / parts[0], parts[0], len(parts) == 1)


def _candidate(
    request: ModelSearchGuardRequest,
    root: tuple[Path, str, bool],
    asked: tuple[str, str, str],
) -> ModelSearchCandidate:
    checkout, repo, _ = root
    repo = repo or request.settings.default_repo
    if not (checkout / ".git").exists():
        checkout = Path(request.registry_root) / repo
    question, flag, value = asked
    return ModelSearchCandidate(
        question=question, repo=repo, checkout=str(checkout), flag=flag, value=value
    )


def _text_search(
    request: ModelSearchGuardRequest, pattern: str, paths: list[str], cwd: str
) -> Outcome:
    asked = question_for(pattern)
    if asked is None:
        return Reason.EXACT_TEXT
    for raw in paths or [""]:
        root = _locate_root(raw, cwd, request.registry_root)
        if root is None:
            continue
        if raw and (Path(cwd) / raw).is_file():
            return Reason.EXACT_PATH
        return _candidate(request, root, asked)
    return Reason.OUTSIDE_REGISTRY


def _walk(
    request: ModelSearchGuardRequest, name: str, paths: list[str], cwd: str
) -> Outcome:
    """A recursive walk (find, ls -R, a named glob): a whole root, or a structure name."""
    if _is_non_code(name) and name.strip("*") != _CONTRACT_FILE:
        return Reason.NON_CODE_FILE
    if re.fullmatch(r"\*(\.\w+)?", name):
        name = ""  # names nothing: judged as a bare walk
    asked = question_for(_named_in_glob(name)) if name else None
    if name and asked is None:
        return Reason.EXACT_TEXT
    for raw in paths or [""]:
        root = _locate_root(raw, cwd, request.registry_root)
        if root is None:
            continue
        if asked is None and not root[2]:
            return Reason.ONE_DIRECTORY
        return _candidate(request, root, asked or ("handlers", "", ""))
    return Reason.OUTSIDE_REGISTRY


def _grep(
    request: ModelSearchGuardRequest, program: str, args: list[str], cwd: str
) -> Outcome:
    recursive = program == "rg"
    valued = _RG_VALUED if program == "rg" else _GREP_VALUED
    pattern, operands, globs = "", [], []
    index = 0
    while index < len(args):
        arg = args[index]
        following = args[index + 1] if index + 1 < len(args) else ""
        if arg in ("-e", "--regexp"):
            pattern, index = following, index + 2
            continue
        if arg in ("-g", "--glob", "-t", "--type") and program == "rg":
            globs.append(following)
        if arg.startswith("--include="):
            globs.append(arg.split("=", 1)[1])
        if arg in valued:
            index += 2
            continue
        if arg.startswith("-") and len(arg) > 1:
            if arg == "--recursive" or (
                not arg.startswith("--") and set("rR") & set(arg)
            ):
                recursive = True
        else:
            operands.append(arg)
        index += 1
    if not pattern and operands:
        pattern = operands.pop(0)
    if globs and all(_is_non_code(g) or g in _NON_CODE_TYPES for g in globs):
        return Reason.NON_CODE_FILE
    if not recursive:
        return Reason.EXACT_PATH
    return _text_search(request, pattern, operands, cwd)


def _find(request: ModelSearchGuardRequest, args: list[str], cwd: str) -> Outcome:
    paths: list[str] = []
    for arg in args:
        if arg.startswith("-") or arg in ("!", "("):
            break
        paths.append(arg)
    if "-maxdepth" in args and args[args.index("-maxdepth") + 1 :][:1] == ["1"]:
        return Reason.ONE_DIRECTORY
    names = [
        args[i + 1]
        for i, arg in enumerate(args[:-1])
        if arg in ("-name", "-iname", "-path", "-wholename")
    ]
    return _walk(request, names[0] if names else "", paths, cwd)


def _bash(request: ModelSearchGuardRequest) -> Outcome:
    allowed: Reason = Reason.NOT_A_SEARCH
    cwd = request.cwd
    for line in request.command.splitlines():
        lexer = shlex.shlex(line, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        try:
            tokens = list(lexer)
        except ValueError:
            continue
        words: list[str] = []
        piped = False
        for token in [*tokens, ";"]:
            if token not in _SEPARATORS:
                words.append(token)
                continue
            while words and re.match(r"^\w+=", words[0]):
                words.pop(0)
            outcome: Outcome | None = None
            if words:
                program, args = words[0].rsplit("/", 1)[-1], words[1:]
                if program == "cd" and args:
                    root = args[0].replace("$OMNI_HOME", request.registry_root)
                    cwd = str(Path(cwd) / root)
                elif program in ("grep", "egrep", "fgrep", "rg") and not piped:
                    outcome = _grep(request, program, args, cwd)
                elif program == "find":
                    outcome = _find(request, args, cwd)
                elif program == "ls" and any(
                    a.startswith("-") and not a.startswith("--") and "R" in a
                    for a in args
                ):
                    outcome = _walk(
                        request, "", [a for a in args if not a.startswith("-")], cwd
                    )
            if isinstance(outcome, ModelSearchCandidate):
                return outcome
            if outcome is not None:
                allowed = outcome
            piped = token in ("|", "|&")
            words = []
    return allowed


def classify(request: ModelSearchGuardRequest) -> Outcome:
    """The graph question a call asks, or why it is allowed without asking."""
    if request.tool_name == "Bash":
        return _bash(request)
    path = request.path
    if request.tool_name == "Grep":
        if _is_non_code(request.glob) or request.glob in _NON_CODE_TYPES:
            return Reason.NON_CODE_FILE
        if path and _is_non_code(path):
            return Reason.NON_CODE_FILE
        return _text_search(
            request, request.pattern, [path] if path else [], request.cwd
        )
    if request.tool_name == "Glob":
        pattern = request.pattern
        directories = pattern.rsplit("/", 1)[0] if "/" in pattern else ""
        if "**" not in pattern and "*" not in directories:
            return Reason.ONE_DIRECTORY
        name = _named_in_glob(pattern)
        if not name:
            return Reason.EXACT_TEXT
        return _walk(request, name, [path] if path else [], request.cwd)
    return Reason.NOT_A_SEARCH


def graph_command(candidate: ModelSearchCandidate) -> str:
    """The exact command a lane runs instead of the search."""
    argument = (
        f" {candidate.flag} {shlex.quote(candidate.value)}" if candidate.flag else ""
    )
    return (
        '"$OMNI_HOME/omnimarket/.venv/bin/python" -m '
        "omnimarket.nodes.node_code_graph_effect lookup "
        f"--question {candidate.question} --repo {candidate.repo}{argument}"
    )


class HandlerCodeGraphSearchGuard:
    def handle(self, request: ModelSearchGuardRequest) -> ModelSearchGuardDecision:
        """The verdict; with no graph answer yet, a candidate the caller must ask about."""
        outcome = classify(request)
        if isinstance(outcome, Reason):
            return ModelSearchGuardDecision(verdict=Verdict.ALLOW, reason=outcome)
        command = graph_command(outcome)
        answer = request.answer
        if answer is None:
            return ModelSearchGuardDecision(
                verdict=Verdict.ALLOW,
                reason=Reason.STRUCTURE_SEARCH,
                graph_command=command,
                candidate=outcome,
            )
        reason = Reason.STRUCTURE_SEARCH
        if answer.status == "timeout":
            reason = Reason.GRAPH_SLOW
        elif answer.status not in ("found", "not-found"):
            reason = Reason.GRAPH_UNAVAILABLE
        elif not answer.answered_from or not any(
            commit.startswith(answer.answered_from)
            for commit in answer.checkout_commits
        ):
            reason = Reason.STALE_INDEX
        elif answer.status == "not-found":
            reason = Reason.NAME_NOT_HELD
        if reason is not Reason.STRUCTURE_SEARCH:
            return ModelSearchGuardDecision(
                verdict=Verdict.ALLOW, reason=reason, graph_command=command
            )
        blocking = request.settings.mode is EnumSearchGuardMode.BLOCK
        return ModelSearchGuardDecision(
            verdict=Verdict.REFUSE if blocking else Verdict.WOULD_REFUSE,
            reason=reason,
            graph_command=command,
            message=(
                "BLOCKED (OMN-26202): this search walks files for code structure that "
                f"the code graph holds. Run: {command}"
            ),
        )
