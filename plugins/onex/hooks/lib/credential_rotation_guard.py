#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
r"""Fail-closed credential admission gate (OMN-17957, OMN-28346).

Operator ruling, 2026-09-05: a value seen in a local transcript, log or ledger is NOT exposure. A
rotation needs real exposure recorded first, approval by the operator or Jake, and every consumer
restarted in the same action. A shell segment matching a configured rotation shape is refused
unless the command carries ``ROTATION-CONSENT: docs/tracking/ROLLING_WORK_LEDGER.md@<row time>``
naming an ``OPERATOR-CONSENT`` row with ``approved_by=``, an APPROVED SCOPE naming the credential
and an OUT OF SCOPE list. Reads of a secret store, and ``kubectl rollout restart``, are not gated.

Matching is by program plus tokens, never raw text (rule 15). A heredoc body is data unless its
program runs it or is a rotation surface (OMN-18175). A script FILE run later is not read.

``gh secret set --body -`` stores the one character ``-`` and is refused (OMN-28150).

A command run inside a pod or container that reads its login or environment is refused with or
without consent; the declared read-only reading (OMN-18505) is the route (OMN-28346).

A command carrying rotation vocabulary that cannot be evaluated is refused, never assumed clean.
The gate proves a citable approval row exists, not that a human said the words.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass
from itertools import groupby, pairwise
from pathlib import Path
from typing import Any, Final

__all__ = [
    "GATE_BIT_NAME",
    "Decision",
    "Finding",
    "Heredoc",
    "Policy",
    "PolicyError",
    "RotationShape",
    "check_bash_command",
    "evaluate_bash_command",
    "load_policy",
    "render_block_reason",
    "split_heredocs",
]

DEFAULT_POLICY_PATH: Final[Path] = (
    Path(__file__).resolve().parent.parent
    / "config"
    / "credential_rotation_policy.json"
)

#: The mask bit this guard is gated by. Named in every refusal so a lane that
#: believes the guard is wrong has a documented route that is not "work around
#: it". See the shell wrapper's header for why it is borrowed.
GATE_BIT_NAME: Final[str] = "PRE_TOOL_AUTHORIZATION_SHIM"

TICKET: Final[str] = "OMN-17957"


#: The citation, read from the raw command text (OMN-18620). ``@<row timestamp>``
#: travels with the row through every ledger roll. A line number does not, and the
#: work-ledger reader has none (OMN-26589), so that form is refused, never resolved.
_CITATION: Final[re.Pattern[str]] = re.compile(
    r"ROTATION-CONSENT:\s*(?P<path>[^\s:@'\"]+)"
    r"(?::(?P<line>\d+)|@(?P<stamp>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z))"
)

#: Shell separators that end one segment and begin another, matched on the TOKEN
#: stream so a quoted separator is not one. A newline is deliberately NOT here:
#: the only newline ``shlex`` emits is an escaped one, which joins two lines.
#: Unquoted newlines are made explicit by ``split_heredocs`` beforehand.
_SEPARATORS: Final[frozenset[str]] = frozenset({";", "&&", "||", "|", "&"})

#: A line-continuation artifact in the token stream: whitespace inside one
#: command, dropped rather than split on.
_CONTINUATION_NEWLINE: Final[str] = "\n"

#: Wrapper programs that prefix a real command. Stripped before the program of a
#: segment is read, so `sudo aws secretsmanager rotate-secret` is still an aws
#: rotation.
_WRAPPERS: Final[frozenset[str]] = frozenset(
    {"sudo", "env", "command", "time", "nohup", "nice", "xargs", "doas"}
)

_ASSIGNMENT: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

#: Programs that RUN their heredoc body as commands. Any other program that no
#: shape names receives its body as data, and the body is dropped. Interpreters
#: (``python``, ``perl``, ``ruby``) are absent: their body is not shell.
_BODY_EXECUTING_PROGRAMS: Final[frozenset[str]] = frozenset(
    {"sh", "bash", "zsh", "ksh", "dash", "ash", "ssh", "docker", "podman"}
)

#: How deep a heredoc body may nest another executed heredoc before the guard
#: stops descending. Three is far past any real command; the bound exists so a
#: pathological payload cannot spend the session's time here.
_MAX_BODY_DEPTH: Final[int] = 3

#: The token left in the visible text where a heredoc redirection stood, so a
#: body can be attributed to the segment that owns it after tokenising. The
#: spelling is chosen to match no shape's credential pattern: every one of those
#: is either anchored to URL/SQL text or restricted to ``[A-Za-z0-9_.-]`` /
#: ``[a-z0-9]``-initial tokens, and ``@`` is in neither class. A test pins that
#: a marker is never reported as the credential.
_HEREDOC_MARKER: Final[str] = "@@onex-heredoc-{index}@@"

#: Characters that end a heredoc delimiter word.
_DELIMITER_STOP: Final[str] = " \t;&|<>()"

#: `approved_by=<name>`, the OMN-17957 rule-22 extension to the rule-18 row.
_APPROVED_BY: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w-])approved_by\s*=\s*([A-Za-z0-9_.-]+)", re.IGNORECASE
)

_REQUIRED_ROW_KIND: Final[str] = "OPERATOR-CONSENT"
_APPROVED_SCOPE: Final[str] = "APPROVED SCOPE:"
_OUT_OF_SCOPE: Final[str] = "OUT OF SCOPE:"

#: Exactly two people may approve, and that is a property of the ruling rather
#: than of the config. A policy naming a different number is refused.
_REQUIRED_APPROVER_COUNT: Final[int] = 2


# Raised rather than defaulting to a permissive policy: a policy that cannot
# be parsed is an unknown policy, and an unknown policy that admits everything
# is a gate reporting green while enforcing nothing.
class PolicyError(RuntimeError):
    """The rotation policy could not be read."""


@dataclass(frozen=True, slots=True)
class RotationShape:
    """One command shape that mutates, issues or revokes a credential."""

    id: str
    description: str
    programs: frozenset[str]
    all_of: tuple[re.Pattern[str], ...]
    any_of: tuple[re.Pattern[str], ...]
    adjacent: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...]
    credential_flags: tuple[str, ...]
    credential_patterns: tuple[re.Pattern[str], ...]
    credential_skips_flag_values: bool


@dataclass(frozen=True, slots=True)
class Policy:
    """The rotation vocabulary and the approver set, read from config."""

    approvers: frozenset[str]
    #: The approver names in config order, for rendering. The ruling reads "the
    #: operator or Jake"; sorting would render it "jake or operator", which
    #: quietly rewrites a quoted ruling into something nobody said.
    approver_display: str
    consent_ledger_paths: frozenset[str]
    consent_ledger_path_prefixes: tuple[str, ...]
    rotation_shapes: tuple[RotationShape, ...]


@dataclass(frozen=True, slots=True)
class Heredoc:
    """One heredoc body, lifted out of the command before it is tokenised."""

    marker: str
    delimiter: str
    body: str


# ``code`` is stable and machine-greppable; ``reason`` says what is wrong and
# ``fix`` says what to do about it. Both are rendered, because a refusal that
# names a problem without naming its remedy is a refusal a lane routes around.
@dataclass(frozen=True, slots=True)
class Finding:
    """One failing admission rule."""

    code: str
    shape_id: str
    credential: str
    reason: str
    fix: str


# ---------------------------------------------------------------------------
# Policy loading
# ---------------------------------------------------------------------------


def _require_str(raw: Any, key: str, source: Path) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise PolicyError(f"{source}: '{key}' must be a non-empty string, got {raw!r}")
    return raw.strip()


def _str_tuple(
    raw: Any, key: str, source: Path, *, allow_empty: bool = False
) -> tuple[str, ...]:
    if raw is None and allow_empty:
        return ()
    if not isinstance(raw, list):
        raise PolicyError(f"{source}: '{key}' must be a list of strings, got {raw!r}")
    if not raw and not allow_empty:
        raise PolicyError(f"{source}: '{key}' must not be empty")
    out: list[str] = []
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            raise PolicyError(
                f"{source}: '{key}' has a blank or non-string entry {entry!r}"
            )
        out.append(entry.strip())
    return tuple(out)


def _compile_all(
    raw: Any, key: str, source: Path, *, allow_empty: bool = False
) -> tuple[re.Pattern[str], ...]:
    compiled: list[re.Pattern[str]] = []
    for pattern in _str_tuple(raw, key, source, allow_empty=allow_empty):
        try:
            compiled.append(re.compile(pattern))
        except re.error as exc:
            raise PolicyError(
                f"{source}: '{key}' entry {pattern!r} is not a valid regex ({exc})"
            ) from exc
    return tuple(compiled)


def _load_shape(raw: Any, source: Path) -> RotationShape:
    if not isinstance(raw, dict):
        raise PolicyError(
            f"{source}: each rotation shape must be an object, got {raw!r}"
        )
    shape_id = _require_str(raw.get("id"), "rotation_shapes[].id", source)
    adjacent_raw = raw.get("adjacent") or []
    if not isinstance(adjacent_raw, list):
        raise PolicyError(f"{source}: {shape_id}: 'adjacent' must be a list of pairs")
    adjacent: list[tuple[re.Pattern[str], re.Pattern[str]]] = []
    for pair in adjacent_raw:
        if not isinstance(pair, list) or len(pair) != 2:
            raise PolicyError(
                f"{source}: {shape_id}: 'adjacent' entries must be two-element lists, got {pair!r}"
            )
        left, right = _compile_all(pair, f"{shape_id}.adjacent", source)
        adjacent.append((left, right))
    return RotationShape(
        id=shape_id,
        description=_require_str(
            raw.get("description"), f"{shape_id}.description", source
        ),
        programs=frozenset(
            _str_tuple(raw.get("programs"), f"{shape_id}.programs", source)
        ),
        all_of=_compile_all(
            raw.get("all_of"), f"{shape_id}.all_of", source, allow_empty=True
        ),
        any_of=_compile_all(
            raw.get("any_of"), f"{shape_id}.any_of", source, allow_empty=True
        ),
        adjacent=tuple(adjacent),
        credential_flags=_str_tuple(
            raw.get("credential_flags"),
            f"{shape_id}.credential_flags",
            source,
            allow_empty=True,
        ),
        credential_patterns=_compile_all(
            raw.get("credential_patterns"),
            f"{shape_id}.credential_patterns",
            source,
            allow_empty=True,
        ),
        credential_skips_flag_values=bool(
            raw.get("credential_skips_flag_values", False)
        ),
    )


# There is no default policy in code. A missing or malformed config refuses
# every rotation until it is repaired, which is loud, rather than silently
# widening what may rotate, which is not.
def load_policy(path: Path | None = None) -> Policy:
    """Read the rotation vocabulary, or raise."""
    source = path or DEFAULT_POLICY_PATH
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise PolicyError(f"rotation policy not found at {source}") from exc
    except json.JSONDecodeError as exc:
        raise PolicyError(f"{source}: not valid JSON ({exc})") from exc
    except OSError as exc:
        raise PolicyError(f"{source}: unreadable ({exc})") from exc
    if not isinstance(raw, dict):
        raise PolicyError(
            f"{source}: top level must be an object, got {type(raw).__name__}"
        )

    approvers = _str_tuple(raw.get("approvers"), "approvers", source)
    if len({a.lower() for a in approvers}) != _REQUIRED_APPROVER_COUNT:
        raise PolicyError(
            f"{source}: 'approvers' must name exactly {_REQUIRED_APPROVER_COUNT} "
            f"distinct people (the operator and Jake, per the 2026-09-05 ruling); "
            f"got {list(approvers)!r}. Widening the approver set is a decision "
            f"about who may authorise a rotation, not a config bump."
        )

    shapes_raw = raw.get("rotation_shapes")
    if not isinstance(shapes_raw, list) or not shapes_raw:
        raise PolicyError(f"{source}: 'rotation_shapes' must be a non-empty list")
    shapes = tuple(_load_shape(entry, source) for entry in shapes_raw)
    seen: set[str] = set()
    for shape in shapes:
        if shape.id in seen:
            raise PolicyError(f"{source}: duplicate rotation shape id {shape.id!r}")
        seen.add(shape.id)

    return Policy(
        approvers=frozenset(a.lower() for a in approvers),
        approver_display=" or ".join(approvers),
        consent_ledger_paths=frozenset(
            _str_tuple(raw.get("consent_ledger_paths"), "consent_ledger_paths", source)
        ),
        consent_ledger_path_prefixes=_str_tuple(
            raw.get("consent_ledger_path_prefixes"),
            "consent_ledger_path_prefixes",
            source,
            allow_empty=True,
        ),
        rotation_shapes=shapes,
    )


# ---------------------------------------------------------------------------
# Command tokenising
# ---------------------------------------------------------------------------


#: The wrapper's rotation pre-filter. An exec with none of it is judged for pod reads only.
_ROTATION_VOCABULARY: Final[re.Pattern[str]] = re.compile(
    r"secret|access-key|access_key|kcadm|alter\s+(?:role|user)", re.IGNORECASE
)


class _Untokenisable(RuntimeError):
    """The command carries rotation vocabulary and cannot be tokenised."""


# ``<<EOF``, ``<<'EOF'``, ``<<"EOF"`` and ``<<\EOF`` all delimit on ``EOF``;
# the quoting decides whether the shell expands the body, which is irrelevant
# here because the body is never executed by this guard.
# Read the heredoc delimiter word at ``index``, resolving its quoting.
def _read_delimiter(line: str, index: int) -> tuple[str, int]:
    parts: list[str] = []
    length = len(line)
    while index < length:
        char = line[index]
        if char in _DELIMITER_STOP:
            break
        if char in "'\"":
            close = line.find(char, index + 1)
            if close == -1:
                parts.append(line[index + 1 :])
                index = length
                break
            parts.append(line[index + 1 : close])
            index = close + 1
            continue
        if char == "\\" and index + 1 < length:
            parts.append(line[index + 1])
            index += 2
            continue
        parts.append(char)
        index += 1
    return "".join(parts), index


# Returns the rewritten line, the heredocs it opened in order, and the quoting
# state at end of line. Only text on THIS line is rewritten: a heredoc body
# lives on the lines that follow, so a single-line command comes back
# byte-identical.
# Replace each heredoc redirection on ``line`` with a marker token.
def _scan_line(
    line: str, quote: str | None, next_index: int
) -> tuple[str, list[tuple[str, bool, str]], str | None]:
    out: list[str] = []
    pending: list[tuple[str, bool, str]] = []
    index = 0
    length = len(line)
    while index < length:
        char = line[index]
        if char == "\\" and quote != "'" and index + 1 < length:
            out.append(line[index : index + 2])
            index += 2
            continue
        if quote is None and char in "'\"":
            quote = char
            out.append(char)
            index += 1
            continue
        if quote is not None and char == quote:
            quote = None
            out.append(char)
            index += 1
            continue
        if quote is None and line.startswith("<<", index):
            if line.startswith("<<<", index):
                # A here-STRING is an argument on this line, not a body.
                out.append("<<<")
                index += 3
                continue
            cursor = index + 2
            if cursor < length and line[cursor] == "-":
                cursor += 1
            while cursor < length and line[cursor] in " \t":
                cursor += 1
            delimiter, cursor = _read_delimiter(line, cursor)
            if not delimiter:
                out.append("<<")
                index += 2
                continue
            marker = _HEREDOC_MARKER.format(index=next_index + len(pending))
            out.append(marker)
            pending.append((delimiter, line[index + 2 : index + 3] == "-", marker))
            index = cursor
            continue
        out.append(char)
        index += 1
    return "".join(out), pending, quote


# An even count is an escaped backslash, which ends the line for real.
# True when ``line`` ends in an odd number of backslashes.
def _is_continuation(line: str) -> bool:
    return (len(line) - len(line.rstrip("\\"))) % 2 == 1


# Returns the visible text -- the command and its arguments, with each heredoc
# redirection replaced by a marker token -- and the bodies by marker. The body
# lines and the terminator line are removed entirely.
#
# The scan tracks quoting the way a shell does, and it does NOT track quoting
# through a body: a body is consumed verbatim from the newline to its
# delimiter. That is what makes an apostrophe in prose harmless here -- it is
# never read as a quote, because the body is never read as shell at all.
def split_heredocs(command: str) -> tuple[str, dict[str, Heredoc]]:
    """Lift every heredoc body out of ``command`` (OMN-18175)."""
    lines = command.split("\n")
    rendered: list[str] = []
    heredocs: dict[str, Heredoc] = {}
    quote: str | None = None
    index = 0
    while index < len(lines):
        text, pending, quote = _scan_line(lines[index], quote, len(heredocs))
        if index + 1 < len(lines) and quote is None and not _is_continuation(text):
            # An unquoted newline ENDS a command. `shlex` treats it as plain
            # whitespace, which silently merged every line of a multi-line
            # command into one segment: the shipped guard admitted
            # `echo hi\naws secretsmanager rotate-secret ...` outright, because
            # the segment's program was `echo`. Heredocs make multi-line
            # commands the normal case here, so the separator is made explicit.
            text = f"{text} ;"
        rendered.append(text)
        index += 1
        for delimiter, strip_tabs, marker in pending:
            body: list[str] = []
            while index < len(lines):
                candidate = lines[index]
                probe = candidate.lstrip("\t") if strip_tabs else candidate
                index += 1
                if probe.rstrip("\r") == delimiter:
                    break
                body.append(candidate)
            heredocs[marker] = Heredoc(
                marker=marker, delimiter=delimiter, body="\n".join(body)
            )
    return "\n".join(rendered), heredocs


# A body can carry a credential value, so the note names the delimiter the
# author chose, the size, and the program the body was handed to -- the three
# facts that make the decision auditable -- and nothing from inside it.
# Record a body that was NOT evaluated, without echoing a byte of it.
def _dropped_body_note(doc: Heredoc, program: str) -> str:
    return (
        f"NOT SELECTED: heredoc body with delimiter {doc.delimiter!r} "
        f"({len(doc.body.encode('utf-8'))} bytes) was redirected to {program!r}, "
        f"which does not run its input, so it is data the command writes rather "
        f"than a command the shell runs and it was not evaluated as a rotation "
        f"(OMN-18175). The command and its arguments were evaluated in full."
    )


# ``shlex`` in POSIX mode resolves quoting for us, so a separator inside a
# quoted string is a token of that string rather than a segment boundary, and
# a quoted rotation verb never becomes the program of a segment.
# Split ``command`` into shell segments, as token lists.
def _segments(
    command: str, separators: frozenset[str] = _SEPARATORS
) -> list[list[str]]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError as exc:  # unbalanced quote, unterminated escape
        raise _Untokenisable(str(exc)) from exc

    out: list[list[str]] = [[]]
    for token in tokens:
        if token == _CONTINUATION_NEWLINE:
            continue
        if token in separators:
            out.append([])
            continue
        out[-1].append(token)
    return [segment for segment in out if segment]


# Leading ``VAR=value`` assignments and wrapper programs are stripped, so an
# inline environment assignment or a ``sudo`` prefix cannot hide the shape.
# Return the program basename and the remaining tokens.
def _program_of(segment: list[str]) -> tuple[str, list[str]]:
    index = 0
    while index < len(segment):
        token = segment[index]
        if _ASSIGNMENT.match(token):
            index += 1
            continue
        basename = os.path.basename(token)
        if basename in _WRAPPERS:
            index += 1
            # `env -u PYTHONPATH aws ...`: skip env's own flags and assignments.
            while index < len(segment) and (
                segment[index].startswith("-") or _ASSIGNMENT.match(segment[index])
            ):
                # `-u NAME` takes a value.
                if segment[index] in {"-u", "-C", "-S"} and index + 1 < len(segment):
                    index += 1
                index += 1
            continue
        return basename, segment[index + 1 :]
    return "", []


def _matches(shape: RotationShape, program: str, tokens: list[str]) -> bool:
    if program not in shape.programs:
        return False
    for pattern in shape.all_of:
        if not any(pattern.search(token) for token in tokens):
            return False
    if shape.any_of or shape.adjacent:
        hit = any(pattern.search(token) for pattern in shape.any_of for token in tokens)
        if not hit:
            hit = any(
                left.search(tokens[i]) and right.search(tokens[i + 1])
                for left, right in shape.adjacent
                for i in range(len(tokens) - 1)
            )
        if not hit:
            return False
    return True


def _credential_of(shape: RotationShape, tokens: list[str]) -> str:
    """Read the credential this segment names, or ``""`` when it names none."""
    for index, token in enumerate(tokens):
        for flag in shape.credential_flags:
            if token == flag and index + 1 < len(tokens):
                return tokens[index + 1].strip()
            if token.startswith(f"{flag}="):
                return token[len(flag) + 1 :].strip()
    candidates = _credential_candidates(shape, tokens)
    for pattern in shape.credential_patterns:
        for token in candidates:
            match = pattern.search(token)
            if match and match.lastindex:
                return match.group(1).strip()
    return ""


# With ``credential_skips_flag_values`` a flag and the value that follows it
# are both skipped. kubectl needs that: without it ``-n demo-ns`` makes the
# NAMESPACE look like the credential, so a grant scoped to the credential is
# checked against the wrong name and a correct rotation is refused. psql must
# NOT set it -- there the credential lives inside the ``-c`` flag's own value.
# The tokens the credential may be read from.
def _credential_candidates(shape: RotationShape, tokens: list[str]) -> list[str]:
    if not shape.credential_skips_flag_values:
        return tokens
    out: list[str] = []
    skip_next = False
    for token in tokens:
        if skip_next:
            skip_next = False
            continue
        if token.startswith("-"):
            skip_next = "=" not in token
            continue
        out.append(token)
    return out


# ---------------------------------------------------------------------------
# A lone dash as a secret value (OMN-28150)
# ---------------------------------------------------------------------------

_SHELL_LEADERS: Final[frozenset[str]] = frozenset(
    {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "("}
)


# The value of ``gh secret set``'s ``-b``/``--body``, or ``None`` when absent.
def _body_flag(tokens: list[str]) -> str | None:
    for index, token in enumerate(tokens):
        if token in ("-b", "--body"):
            return tokens[index + 1] if index + 1 < len(tokens) else None
        if token.startswith("--body="):
            return token.removeprefix("--body=")
        if token.startswith("-b"):
            return token[2:].removeprefix("=")
    return None


def _stores_lone_dash(command: str, depth: int = 0) -> bool:
    """True when ``command``, or a script it carries inline, would store ``-``."""
    visible, heredocs = split_heredocs(command)
    for pipeline in _segments(visible, _SEPARATORS - {"|"}):
        fed_dash = False  # the previous pipeline stage printed only a dash
        for piped, group in groupby(pipeline, "|".__eq__):
            if piped:
                continue
            words = list(group)
            while words and words[0] in _SHELL_LEADERS:
                words = words[1:]
            program, tokens = _program_of(words)
            bodies = [heredocs[t].body for t in tokens if t in heredocs]
            if program == "gh" and "secret" in tokens and "set" in tokens:
                value = _body_flag(tokens)
                here = any(a == "<<<" and b == "-" for a, b in pairwise(tokens))
                stdin = fed_dash or here or any(b.strip() == "-" for b in bodies)
                if value == "-" or (not value and stdin):
                    return True
            scripts: list[str] = []
            if program in _BODY_EXECUTING_PROGRAMS:
                scripts = bodies + [
                    b
                    for a, b in pairwise(tokens)
                    if a.startswith("-") and a.endswith("c")
                ]
            if program == "ssh":
                scripts += [t for t in tokens if " " in t]
            if depth < _MAX_BODY_DEPTH and any(
                "secret" in text and _stores_lone_dash(text, depth + 1)
                for text in scripts
            ):
                return True
            printed = [t for t in tokens if t not in ("-n", "-e", "%s", "%s\\n")]
            fed_dash = program in ("echo", "printf") and printed == ["-"]
    return False


_LONE_DASH: Final[Finding] = Finding(
    code="secret_value_is_lone_dash",
    shape_id="gh_secret_set",
    credential="",
    reason=(
        "this would store the single character '-' as the secret: gh takes "
        "`--body -` literally and does not read stdin for it (OMN-28150)"
    ),
    fix=(
        "pipe the value on stdin with no --body, for example "
        "`<command that prints the value> | gh secret set <NAME> --repo "
        "<owner/repo>`. A consent citation does not admit a lone dash"
    ),
)


# ---------------------------------------------------------------------------
# A login or environment read inside a pod or container (OMN-28346)
# ---------------------------------------------------------------------------

_EXEC_CLIENTS: Final = re.compile(
    r"(?:kubectl|oc|docker(?:-compose)?|podman|nerdctl|crictl)$"
)
_SHELLS: Final = re.compile(r"(?:ba|z|da|a|k)?sh$")
_SCRIPT_RUNNERS: Final[re.Pattern[str]] = re.compile(
    r"(?:(?:ba|z|da|a|k)?sh|python[\d.]*|node|ruby|perl)$"
)
#: Tokens that may stand before the exec client without making it an argument.
_EXEC_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"(?:[A-Za-z_]\w*=.*|-.*|\d+[smhd]?|sudo|doas|env|command|time|timeout|nohup|nice"
    r"|xargs|stdbuf|k3s|do|then|else|elif|if|while|until|!|\{|\$)$",
    re.DOTALL,
)
_VALUE_FLAGS: Final = re.compile(
    r"(?:-[ncseuwpfH]|--(?:namespace|container|context|kubeconfig|cluster|server|env|env-file"
    r"|user|workdir|project-name|file|profile|index))$"
)
_ENV_READ: Final[re.Pattern[str]] = re.compile(
    r"os\.(?:environ|getenv)|from\s+os\s+import\b[^\n;]*(?:environ|getenv)|process\.env"
    r"|\bENV(?:\[|\.fetch)|System\.getenv|/proc/[^/\s]+/environ"
    r"|\$\{?\w*(?:PASSWORD|SASL|DB_URL|DATABASE_URL)"
    r"|\b(?=PG|[A-Z0-9]*_)[A-Z0-9_]*(?:PASSWORD|SASL|DB_URL|DATABASE_URL)"
)
_SUBSTITUTION: Final[re.Pattern[str]] = re.compile(r"(?:\$\(|`)(.*)(?:\)|`)", re.DOTALL)
_SHELL_BREAKS: Final[frozenset[str]] = _SEPARATORS | {"(", ")"}


def _dumps_environment(words: list[str]) -> bool:
    """True when this one shell command prints the environment it runs in."""
    while words and (words[0] in _SHELL_LEADERS or _ASSIGNMENT.match(words[0])):
        words = words[1:]
    if not words:
        return False
    program, args = os.path.basename(words[0]), words[1:]
    if program == "env":
        while args and (args[0].startswith("-") or _ASSIGNMENT.match(args[0])):
            args = args[2 if args[0] == "-u" else 1 :]
        return not args or args[0][0] in "<>" or _dumps_environment(args)
    if program in ("set", "export", "declare", "typeset"):
        return not args or args[0] in ("-p", "-x", "-xp")
    return program == "printenv" or (
        program == "compgen" and args[:1] in (["-e"], ["-v"])
    )


def _script_reads(script: str, depth: int = 0) -> bool:
    """True when a shell script run inside a container reads its login or environment."""
    if _ENV_READ.search(script):
        return True
    visible, heredocs = split_heredocs(script)
    for words in _segments(visible, _SHELL_BREAKS):
        nested = [
            b for a, b in pairwise(words) if a.startswith("-") and a.endswith("c")
        ]
        if _dumps_environment(words) or (
            depth < _MAX_BODY_DEPTH
            and any(_script_reads(text, depth + 1) for text in nested)
        ):
            return True
    return any(_script_reads(d.body, depth + 1) for d in heredocs.values() if depth < 1)


def _after_flags(tokens: list[str]) -> list[str]:
    while tokens and tokens[0].startswith("-") and tokens[0] != "--":
        tokens = tokens[2 if _VALUE_FLAGS.match(tokens[0]) else 1 :]
    return tokens


def _exec_arguments(words: list[str], remote: bool) -> list[str] | None:
    """What follows ``exec`` when this command runs an exec client, else ``None``."""
    for index, word in enumerate(words):
        if _EXEC_CLIENTS.match(os.path.basename(word)):
            rest = _after_flags(words[index + 1 :])
            if rest[:1] in (["compose"], ["container"]):
                rest = _after_flags(rest[1:])
            return rest[1:] if rest[:1] == ["exec"] else None
        if not remote and not _EXEC_PREFIX.match(word):
            return None
    return None


def _exec_reads(args: list[str], feeds: list[str]) -> bool:
    """True when the in-container part of an exec, or the script fed to it, reads."""
    if "--" in args:
        inner = args[args.index("--") + 1 :]
    else:
        inner = _after_flags(args)[1:]
    for index, token in enumerate(inner):
        if token[:1] in ("<", ">") or token.startswith("@@onex-heredoc-"):
            inner = inner[:index]
            break
    if _dumps_environment(inner) or _ENV_READ.search(" ".join(inner)):
        return True
    runners = [
        os.path.basename(t) for t in inner if _SCRIPT_RUNNERS.match(os.path.basename(t))
    ]
    if not runners:
        return False
    if not _SHELLS.match(runners[0]):
        return any(_ENV_READ.search(text) for text in feeds)
    inline = [b for a, b in pairwise(inner) if a.startswith("-") and a.endswith("c")]
    return any(_script_reads(text) for text in inline + feeds)


def _reads_pod_login(command: str, depth: int = 0) -> bool:
    """True when ``command`` execs into a container and reads its login or environment."""
    visible, heredocs = split_heredocs(command)
    for pipeline in _segments(visible, _SHELL_BREAKS - {"|"}):
        piped: list[str] = []
        for is_pipe, group in groupby(pipeline, "|".__eq__):
            if is_pipe:
                continue
            words = list(group)
            bodies = [heredocs[t].body for t in words if t in heredocs]
            program = _program_of([w for w in words if w not in _SHELL_LEADERS])[0]
            args = _exec_arguments(words, program == "ssh")
            if args is not None:
                feeds = bodies + piped + [b for a, b in pairwise(args) if a == "<<<"]
                if "<" in args or "cat" in piped:
                    # A script written by a heredoc earlier in this command, then fed.
                    feeds += [d.body for d in heredocs.values()]
                if _exec_reads(args, feeds):
                    return True
            nested = [m.group(1) for w in words if (m := _SUBSTITUTION.search(w))]
            if program == "ssh" or _SHELLS.match(program):
                nested += bodies + [w for w in words if " " in w]
            if depth < _MAX_BODY_DEPTH and any(
                "exec" in text and _reads_pod_login(text, depth + 1) for text in nested
            ):
                return True
            piped += [" ".join(words), *bodies, program]
    return False


_POD_LOGIN: Final[Finding] = Finding(
    code="pod_login_read",
    shape_id="in_pod_exec",
    credential="",
    reason=(
        "this runs a command or script inside a running pod or container that reads "
        "its login or environment"
    ),
    fix=(
        "use the declared read-only reading (OMN-18505) instead; if it does not answer "
        "your question, report that. An exec that reads no login and no environment "
        "variable is allowed"
    ),
)


def _pod_login_findings(command: str) -> list[Finding]:
    try:
        hit = _reads_pod_login(command)
    except _Untokenisable:
        hit = bool(re.search(r"\bexec\b", command) and _ENV_READ.search(command))
    return [_POD_LOGIN] if hit else []


# ---------------------------------------------------------------------------
# The consent row
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _ConsentVerdict:
    code: str | None
    reason: str
    fix: str
    scope: str


def _citation_path_is_canonical(cited: str, policy: Policy) -> bool:
    normalised = cited.strip().lstrip("./")
    if ".." in Path(normalised).parts or Path(normalised).is_absolute():
        return False
    if normalised in policy.consent_ledger_paths:
        return True
    return any(
        normalised.startswith(prefix) for prefix in policy.consent_ledger_path_prefixes
    )


#: The work-ledger reader node's name for the consent read (OMN-26589), and the bound on it.
#: The reader node can answer slowly, so the read is bounded; a read that did not answer is an
#: unreadable ledger, which this guard refuses (an unverifiable rotation is never assumed clean).
CONSENT_READER: Final[str] = "credential-rotation-consent"
READ_TIMEOUT_S: Final[int] = 25

#: One point read: the rows stamped at one instant with one kind, at any age, from the reader
#: node. Run by the dispatch venv, which holds the node; argv carries reader, stamp and kind.
#: Exit 0 answered (rows on stdout, possibly none), exit 2 the node did not answer.
_ROW_AT_PROGRAM: Final[str] = (
    "import sys\n"
    "from datetime import datetime\n"
    "from omnimarket.nodes.node_work_ledger_reader_effect.adapters.rows_read import "
    "LedgerRowsUnreadableError, read_row_at\n"
    "try:\n"
    "    rows = read_row_at(sys.argv[1], "
    "datetime.fromisoformat(sys.argv[2].replace('Z', '+00:00')), sys.argv[3])\n"
    "except LedgerRowsUnreadableError as exc:\n"
    "    sys.stderr.write(str(exc) + '\\n')\n"
    "    sys.exit(2)\n"
    "sys.stdout.write('\\n'.join(rows) + '\\n' if rows else '')\n"
)


class _ConsentReadError(Exception):
    """The reader node did not answer; the consent row cannot be told present or absent."""


# Never opens a ledger file. A node that did not answer raises ``_ConsentReadError``;
# zero rows is a real answer (absent), and more than one is the caller's ambiguity.
def _consent_rows_at(stamp: str, root: Path) -> list[str]:
    """Every OPERATOR-CONSENT row stamped ``stamp``, from the work-ledger reader node."""
    python = f"{root}/.onex-dispatch-venv/bin/python"
    try:
        done = subprocess.run(
            [
                python,
                "-I",
                "-c",
                _ROW_AT_PROGRAM,
                CONSENT_READER,
                stamp,
                _REQUIRED_ROW_KIND,
            ],
            capture_output=True,
            text=True,
            timeout=READ_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _ConsentReadError(str(exc)) from exc
    if done.returncode != 0:
        raise _ConsentReadError(
            done.stderr.strip()[:200] or f"reader exited {done.returncode}"
        )
    return [line for line in done.stdout.splitlines() if line.strip()]


# First field, not "contains": a row body routinely quotes other rows'
# timestamps, and matching those would resolve a citation to a row that merely
# mentions the one meant.
# Every row whose FIRST field is exactly ``stamp``.
def _rows_with_stamp(rows: list[str], stamp: str) -> list[str]:
    return [row for row in rows if row.split("|", 1)[0].strip() == stamp]


# Echoing the author's own form matters: telling someone their line citation
# is wrong by quoting a timestamp they never typed sends them looking in the
# wrong place.
# The citation as the author wrote it, for use in refusal text.
def _cited_ref(cited: str, match: re.Match[str]) -> str:
    stamp = match.group("stamp")
    return f"{cited}@{stamp}" if stamp is not None else f"{cited}:{match.group('line')}"


def _read_consent_row(
    command: str, policy: Policy, registry_root: Path
) -> _ConsentVerdict | None:
    """Resolve the citation in ``command``, or ``None`` when there is none."""
    match = _CITATION.search(command)
    if match is None:
        return None

    cited = match.group("path")
    if not _citation_path_is_canonical(cited, policy):
        allowed = ", ".join(sorted(policy.consent_ledger_paths))
        return _ConsentVerdict(
            code="consent_path_not_canonical",
            reason=(
                f"the citation names {cited!r}, which is not the append-only "
                f"coordination surface a consent row lives in"
            ),
            fix=(
                f"cite a row in {allowed} (or a docs/tracking/archive/ roll), "
                "appended through scripts/ledger_lock.py. A lane that may cite "
                "any file it can write has not been authorised by anybody"
            ),
            scope="",
        )

    stamp = match.group("stamp")
    if stamp is None:
        # A line number names a position in one file, and no file is read any more: the
        # row's timestamp is the one address that travels with the row (OMN-26589).
        return _ConsentVerdict(
            code="consent_line_form_unresolvable",
            reason=(
                f"the citation {_cited_ref(cited, match)} names a line, and the ledger "
                "is read from the work-ledger reader node, which has no line numbers"
            ),
            fix=(
                f"cite the row as {cited}@<row timestamp>, copied from the consent "
                "row itself, which a ledger roll cannot move"
            ),
            scope="",
        )
    try:
        located = _rows_with_stamp(_consent_rows_at(stamp, registry_root), stamp)
    except _ConsentReadError as exc:
        return _ConsentVerdict(
            code="consent_ledger_unreadable",
            reason=f"the work-ledger reader node did not answer ({exc})",
            fix=(
                "set OMNI_HOME to the registry root whose dispatch venv holds the "
                "reader node, and retry once the node answers"
            ),
            scope="",
        )
    if not located:
        return _ConsentVerdict(
            code="consent_stamp_absent",
            reason=f"no {_REQUIRED_ROW_KIND} row in the ledger carries the timestamp {stamp}",
            fix=(
                "cite the timestamp the consent row actually opens with, "
                "copied from the row rather than retyped"
            ),
            scope="",
        )
    if len(located) > 1:
        # AMBIGUITY IS A REFUSAL, never a pick. Two lanes can append inside
        # the same second, so a timestamp is not guaranteed unique, and
        # choosing one of several rows would mean this guard authorising a
        # rotation against a row nobody cited.
        return _ConsentVerdict(
            code="consent_stamp_ambiguous",
            reason=(
                f"{len(located)} rows carry the timestamp {stamp}, so the "
                "citation does not name one row"
            ),
            fix=(
                "have the approver re-append the consent row so its timestamp is unique"
            ),
            scope="",
        )
    row = located[0]
    fields = [field.strip() for field in row.split("|")]
    if _REQUIRED_ROW_KIND not in fields:
        return _ConsentVerdict(
            code="consent_row_not_operator_consent",
            reason=(
                f"{_cited_ref(cited, match)} is not an {_REQUIRED_ROW_KIND} row -- its "
                f"fields are {fields[:3]!r}"
            ),
            fix=(
                f"cite a row whose second field is exactly {_REQUIRED_ROW_KIND}. "
                "A CLAIM, NOTE or TERMINAL row records what a lane did; it does "
                "not authorise anything"
            ),
            scope="",
        )

    scope_fields = [f for f in fields if f.upper().startswith(_APPROVED_SCOPE)]
    out_fields = [f for f in fields if f.upper().startswith(_OUT_OF_SCOPE)]
    scope = scope_fields[0][len(_APPROVED_SCOPE) :].strip() if scope_fields else ""
    if not scope or not out_fields or not out_fields[0][len(_OUT_OF_SCOPE) :].strip():
        return _ConsentVerdict(
            code="consent_missing_scope_list",
            reason=(
                f"{_cited_ref(cited, match)} does not carry both a non-empty "
                f"'{_APPROVED_SCOPE}' and a non-empty '{_OUT_OF_SCOPE}' list"
            ),
            fix=(
                "both lists are required. The OUT OF SCOPE half is the one that "
                "BOUNDS the grant, and a row missing it looks identical to a "
                "valid one to the next lane that cites it"
            ),
            scope="",
        )

    approver_match = _APPROVED_BY.search(row)
    approver = approver_match.group(1).lower() if approver_match else ""
    if approver not in policy.approvers:
        named = " or ".join(sorted(policy.approvers))
        return _ConsentVerdict(
            code="consent_approver_not_authorized",
            reason=(
                f"{_cited_ref(cited, match)} carries approved_by={approver or '(absent)'}, "
                f"which is not {named}"
            ),
            fix=(
                f"a credential rotation is approved by {named} and by nobody "
                "else. No agent, lane or codex message is approval, and a lane "
                "cannot approve itself"
            ),
            scope="",
        )

    return _ConsentVerdict(code=None, reason="", fix="", scope=scope)


# True when ``scope`` names ``credential``, matched on word boundaries.
def _scope_names(scope: str, credential: str) -> bool:
    if not credential:
        return False
    return (
        re.search(
            rf"(?<![\w.-]){re.escape(credential)}(?![\w.-])", scope, re.IGNORECASE
        )
        is not None
    )


# ---------------------------------------------------------------------------
# The check
# ---------------------------------------------------------------------------


# ``notes`` carries every heredoc body that was NOT evaluated. It is written
# to the hook log on the allow path so a non-selection is auditable rather
# than invisible: a guard that silently narrows what it looks at is
# indistinguishable from a guard that is not running.
@dataclass(frozen=True, slots=True)
class Decision:
    """The verdict for one Bash command, and what was left out of it."""

    findings: list[Finding]
    notes: list[str]


# Raises ``_Untokenisable`` when the command and its arguments -- or the body
# of a heredoc that is executed -- cannot be parsed.
def _selection_surface(
    command: str, policy: Policy, depth: int = 0
) -> tuple[list[tuple[str, list[str]]], list[str], list[str]]:
    """Return the ``(program, tokens)`` segments to match, the notes, and the text a consent citation may be written in."""
    visible, heredocs = split_heredocs(command)
    shape_programs = {
        program for shape in policy.rotation_shapes for program in shape.programs
    }
    segments: list[tuple[str, list[str]]] = []
    notes: list[str] = []
    citation_text: list[str] = [visible]
    claimed: set[str] = set()

    for raw_segment in _segments(visible):
        program, tokens = _program_of(raw_segment)
        if not program:
            continue
        owned = [heredocs[token] for token in tokens if token in heredocs]
        claimed.update(doc.marker for doc in owned)
        enriched = list(tokens)
        for doc in owned:
            if program in shape_programs:
                # The body is stdin to a credential-surface program, which makes
                # it an argument of that command: `psql <<EOF ALTER ROLE ...` is
                # the rotation `psql -c "ALTER ROLE ..."` is.
                enriched.append(doc.body)
                citation_text.append(doc.body)
            elif program in _BODY_EXECUTING_PROGRAMS and depth < _MAX_BODY_DEPTH:
                inner_segments, inner_notes, inner_text = _selection_surface(
                    doc.body, policy, depth + 1
                )
                segments.extend(inner_segments)
                notes.extend(inner_notes)
                citation_text.extend(inner_text)
            else:
                notes.append(_dropped_body_note(doc, program))
        segments.append((program, enriched))

    for marker, doc in heredocs.items():
        if marker not in claimed:
            notes.append(_dropped_body_note(doc, "(no command)"))

    return segments, notes, citation_text


# An empty list admits the command. A command matching no rotation shape --
# every read, and every unrelated command -- returns an empty list without
# ever touching the ledger.
def check_bash_command(command: Any, policy: Policy, omni_home: Path) -> list[Finding]:
    """Return every failing rule for one Bash command."""
    return evaluate_bash_command(command, policy, omni_home).findings


def evaluate_bash_command(command: Any, policy: Policy, omni_home: Path) -> Decision:
    """Decide one Bash command, and report what was excluded from the decision."""
    if not isinstance(command, str) or not command.strip():
        return Decision(
            findings=[
                Finding(
                    code="unevaluable",
                    shape_id="",
                    credential="",
                    reason=(
                        f"the Bash call carries no command string (got "
                        f"{type(command).__name__}), so a rotation cannot be "
                        f"ruled out"
                    ),
                    fix="re-issue the call with the command as a string",
                )
            ],
            notes=[],
        )

    try:
        segments, notes, citation_parts = _selection_surface(command, policy)
        dash = [_LONE_DASH] if _stores_lone_dash(command) else []
    except _Untokenisable as exc:
        if not _ROTATION_VOCABULARY.search(command):
            return Decision(findings=_pod_login_findings(command), notes=[])
        return Decision(
            findings=[
                Finding(
                    code="unevaluable",
                    shape_id="",
                    credential="",
                    reason=(
                        f"the command carries credential-rotation vocabulary and "
                        f"cannot be tokenised ({exc}), so the guard cannot tell "
                        f"which credential it mutates"
                    ),
                    fix=(
                        "balance the quoting and re-issue the command. An "
                        "unverifiable rotation is refused, never assumed clean. "
                        "Note that a heredoc BODY is no longer read as shell "
                        "(OMN-18175), so this is an unbalanced quote in the "
                        "command itself or in a heredoc that is executed"
                    ),
                )
            ],
            notes=[],
        )

    hits: list[tuple[RotationShape, str]] = []
    for program, tokens in segments:
        for shape in policy.rotation_shapes:
            if _matches(shape, program, tokens):
                hits.append((shape, _credential_of(shape, tokens)))
                break

    dash += _pod_login_findings(command)
    if not hits:
        return Decision(findings=dash, notes=notes)

    consent = _read_consent_row("\n".join(citation_parts), policy, omni_home)
    findings: list[Finding] = list(dash)

    if consent is None:
        for shape, credential in hits:
            findings.append(
                Finding(
                    code="rotation_without_consent",
                    shape_id=shape.id,
                    credential=credential,
                    reason=(
                        f"{shape.description} -- and the command carries no "
                        f"consent citation"
                    ),
                    fix=(
                        f"do not rotate. If the credential is genuinely exposed "
                        f"and the operator or Jake has approved it, append the "
                        f"OPERATOR-CONSENT row through scripts/ledger_lock.py "
                        f"and cite it as 'ROTATION-CONSENT: {sorted(policy.consent_ledger_paths)[0]}@<row timestamp>'"
                    ),
                )
            )
        return Decision(findings=findings, notes=notes)

    if consent.code is not None:
        for shape, credential in hits:
            findings.append(
                Finding(
                    code=consent.code,
                    shape_id=shape.id,
                    credential=credential,
                    reason=consent.reason,
                    fix=consent.fix,
                )
            )
        return Decision(findings=findings, notes=notes)

    for shape, credential in hits:
        if not credential:
            findings.append(
                Finding(
                    code="credential_unnamed",
                    shape_id=shape.id,
                    credential="",
                    reason=(
                        f"{shape.description} -- but the command names no "
                        f"credential the guard can read, so the cited consent "
                        f"scope cannot be checked against it"
                    ),
                    fix=(
                        "name the credential explicitly on the command line so "
                        "the grant can be matched to it"
                    ),
                )
            )
            continue
        if not _scope_names(consent.scope, credential):
            findings.append(
                Finding(
                    code="consent_scope_omits_credential",
                    shape_id=shape.id,
                    credential=credential,
                    reason=(
                        f"the cited row's APPROVED SCOPE does not name "
                        f"{credential!r}; it reads: {consent.scope}"
                    ),
                    fix=(
                        f"a grant authorises the credentials its scope names and "
                        f"no others. Get {credential!r} named in an APPROVED "
                        f"SCOPE, or do not rotate it"
                    ),
                )
            )

    return Decision(findings=findings, notes=notes)


def render_block_reason(findings: list[Finding], policy: Policy) -> str:
    """Render one refusal that states the ruling, the bar, and every failure."""
    pod = [
        f"BLOCKED (OMN-28346): {f.reason}.\n      fix: {f.fix}\nTo disable this guard "
        f"deliberately: onex hooks disable {GATE_BIT_NAME}"
        for f in findings
        if f.code == _POD_LOGIN.code
    ]
    findings = [f for f in findings if f.code != _POD_LOGIN.code]
    if not findings:
        return "\n".join(pod)
    approvers = policy.approver_display
    lines = [
        f"BLOCKED: this looks like a credential rotation, re-issue or revoke, "
        f"and it is not authorised ({TICKET}).",
        "",
        (
            "Operator ruling, 2026-09-05, firm. Credential rotations keep being "
            "performed because an agent decided that a value it saw in a local "
            "transcript, log, scratch file or ledger was a leak. A value that "
            "never left the computer is NOT exposure and is not a reason to "
            "rotate; the 2026-08-30 rotation taken on exactly that reasoning "
            "froze secret sync cluster-wide for five days. Rotate only for real "
            "exposure -- pushed to a remote, posted to Slack/Linear/GitHub, "
            "printed into CI logs, or handed outside -- with the exposure path "
            f"recorded FIRST; every rotation is approved explicitly by "
            f"{approvers} and by nobody else; and every rotation enumerates and "
            "restarts or re-reads EVERY consumer in the same action, with "
            "readback. No agent, lane or codex message is approval."
        ),
        "",
    ]
    for finding in findings:
        target = f" [{finding.credential}]" if finding.credential else ""
        lines.append(
            f"  * [{finding.code}] {finding.shape_id}{target}: {finding.reason}"
        )
        lines.append(f"      fix: {finding.fix}")
    lines.extend(
        [
            "",
            (
                "To proceed on a real, approved exposure, carry the citation on "
                f"the command line or in an inline assignment: 'ROTATION-CONSENT: {sorted(policy.consent_ledger_paths)[0]}@<row timestamp>' "
                "pointing at an OPERATOR-CONSENT row (omni_home CLAUDE.md rules "
                "18 and 22) that carries approved_by=<"
                + "|".join(sorted(policy.approvers))
                + ">, an APPROVED SCOPE naming this credential, and an OUT OF "
                "SCOPE list."
            ),
            (
                "Reads are never gated: get, describe, list, -o name, "
                "get-secret-value, gh secret list, and kubectl rollout restart "
                "all pass untouched."
            ),
            f"To disable this guard deliberately: onex hooks disable {GATE_BIT_NAME}",
            *pod,
        ]
    )
    return "\n".join(lines)


def _block(reason: str) -> int:
    json.dump({"decision": "block", "reason": reason}, sys.stdout)
    sys.stdout.write("\n")
    return 3


# Exit codes: ``0`` allow, ``3`` block (payload on stdout), ``1`` the guard
# itself could not decide. The shell wrapper treats ``1`` as a block too -- a
# command carrying rotation vocabulary that cannot be evaluated is refused,
# never assumed clean.
def main(argv: list[str] | None = None) -> int:
    """Hook entry point. Reads the PreToolUse JSON on stdin."""
    parser = argparse.ArgumentParser(description="credential-rotation admission gate")
    parser.add_argument(
        "--policy",
        type=Path,
        default=None,
        help="override the shipped rotation policy (tests only)",
    )
    args = parser.parse_args(argv)

    raw = sys.stdin.read()
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        sys.stderr.write(f"unparseable hook JSON on stdin: {exc}\n")
        return 1
    if not isinstance(payload, dict):
        sys.stderr.write("hook JSON on stdin is not an object\n")
        return 1

    if payload.get("tool_name") != "Bash":
        return 0

    try:
        policy = load_policy(args.policy)
    except PolicyError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1

    home_raw = os.environ.get("OMNI_HOME")
    if not home_raw:
        # Resolved fail-fast rather than defaulted (omni_home CLAUDE.md rule 8).
        # A silent default here would resolve every citation against the wrong
        # tree, which is a gate that reads a file nobody wrote.
        sys.stderr.write(
            "OMNI_HOME is not set, so a consent citation cannot be resolved\n"
        )
        omni_home = Path("/nonexistent-omni-home")
    else:
        omni_home = Path(home_raw)

    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None

    decision = evaluate_bash_command(command, policy, omni_home)
    if decision.findings:
        return _block(render_block_reason(decision.findings, policy))
    if decision.notes:
        # The allow path speaks only when something was left out of the
        # decision. The wrapper captures this stream and writes it to the hook
        # log; it never reaches the transcript.
        json.dump({"decision": "allow", "notes": decision.notes}, sys.stdout)
        sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
