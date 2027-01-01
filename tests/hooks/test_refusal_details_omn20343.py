# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Actionable refusal diagnostics must survive the real shell-to-ledger seam."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.hooks.test_refusal_row_lane_omn19381 import Sandbox

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
HOOKS = ROOT / "plugins/onex/hooks"
LIB = HOOKS / "lib"


@pytest.fixture
def guard_box(tmp_path):
    box = Sandbox(tmp_path)
    plugin = tmp_path / "plugin"
    shutil.copytree(HOOKS, plugin / "hooks")
    # Keep interpreter selection and paths hermetic; retain the actual wrapper,
    # decision modules, refusal seam, recorder and stand-in locked ledger writer.
    (plugin / "hooks/scripts/common.sh").write_text(
        f"PYTHON_CMD={shlex.quote(sys.executable)}\nlog() {{ :; }}\n"
    )
    (plugin / "hooks/scripts/onex-paths.sh").write_text(
        f"ONEX_HOOK_LOG={shlex.quote(str(tmp_path / 'hook.log'))}\n"
    )
    box.home.joinpath(".onex_state").mkdir()
    env = box.env({"CLAUDE_PLUGIN_ROOT": str(plugin)})
    return box, plugin, env


def run_guard(guard_box, script, payload):
    box, plugin, env = guard_box
    proc = subprocess.run(
        ["bash", str(plugin / "hooks/scripts" / script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )
    # The production recorder is asynchronous. Wait for it without touching the
    # ledger of record or requiring a fixed delay on a fast host.
    import time

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if box.ledger.read_text().count("| FRICTION |"):
            break
        time.sleep(0.02)
    return proc, box.ledger.read_text()


def test_secret_leak_refusal_detail_names_pattern(guard_box):
    box, _, _ = guard_box
    secret = "ghp_" + "Z" * 36
    payload = box.payload()
    payload["last_assistant_message"] = "Report\n" + secret
    proc, row = run_guard(guard_box, "subagent_stop_secret_leak_guard.sh", payload)
    assert proc.returncode == 2
    assert "pattern=github-pat" in row
    assert "line=2" in row
    assert secret not in row + proc.stdout + proc.stderr
    assert "pattern=github-pat" in proc.stdout


def test_done_flip_refusal_detail_names_rule(guard_box):
    box, plugin, _ = guard_box
    # The decision core emits the same shape as production, with a long preface
    # before the missing repo binding. The wrapper must not lose that citation.
    reason = (
        "no_bound_dod_receipt for OMN-20343: "
        + "guidance " * 60
        + "What is missing: AC1: contracts/OMN-20343.yaml has no binds_ac entry. "
        + "Ticked boxes do not substitute for it"
    )
    (plugin / "hooks/lib/done_flip_guard.py").write_text(
        "import json,sys\n"
        f"sys.stderr.write({json.dumps({'decision': 'block', 'reason': reason})!r}+'\\n')\n"
        "sys.exit(2)\n"
    )
    proc, row = run_guard(guard_box, "pre_tool_use_done_flip_guard.sh", box.payload())
    assert proc.returncode == 2
    # OMN-27212: the recorder no longer rewrites the verdict into a rule= summary.
    # The row's own cell is cut by the row-decision node the lock lists, which
    # omnimarket owns, so the row proves only the verdict's leading text here;
    # extract_detail itself is proven whole below.
    assert "no_bound_dod_receipt for OMN-20343: " in row
    assert "rule=no_bound_dod_receipt" not in row
    from omniclaude.nodes.node_hook_refusal_record_effect.handlers.handler_hook_refusal_record import (
        extract_detail,
    )

    assert extract_detail(json.dumps({"decision": "block", "reason": reason})) == reason


def _has_variable_component(argument):
    return not argument.startswith("'") and bool(
        re.search(r"(?<!\\)\$(?:[a-zA-Z_0-9@*#?!-]|\{|\()", argument)
    )


def _refusal_calls(
    line: str, name: str = "hook_record_refusal", position: int = 2
) -> list[str]:
    """Argument ``position`` of every call of ``name`` on one logical line."""
    segments: list[str] = []
    current: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    while i < len(line):
        char = line[i]
        if escaped:
            current.append(char)
            escaped = False
            i += 1
            continue
        if char == "\\" and not in_single:
            current.append(char)
            escaped = True
            i += 1
            continue
        if char == "'" and not in_double:
            in_single = not in_single
            current.append(char)
            i += 1
            continue
        if char == '"' and not in_single:
            in_double = not in_double
            current.append(char)
            i += 1
            continue
        if not in_single and not in_double:
            if char == "#" and (not current or current[-1].isspace()):
                break
            if char == ";" or line.startswith(("&&", "||"), i):
                segments.append("".join(current))
                current = []
                i += 1 if char == ";" else 2
                continue
        current.append(char)
        i += 1
    segments.append("".join(current))

    calls: list[str] = []
    for segment in segments:
        stripped = re.sub(r"^\s*(?:(?:then|else|do)\s+)+", "", segment).strip()
        if not re.match(rf"{name}(?=\s|\(|$)", stripped):
            continue
        if re.match(rf"{name}\s*\(\)", stripped):
            continue
        try:
            args = shlex.split(stripped, comments=True, posix=False)
        except ValueError:
            calls.append("")
            continue
        if not args or args[0] != name:
            continue
        calls.append(args[position] if len(args) > position else "")
    return calls


@pytest.mark.parametrize(
    ("argument", "dynamic"),
    [
        ('"constant detail"', False),
        ("'$literal_variable'", False),
        ('"\\$escaped_variable"', False),
        ('"$DETAIL"', True),
        ('"rule=${RULE}"', True),
        ('"$(verdict)"', True),
    ],
)
def test_refusal_detail_not_constant_parser(argument, dynamic):
    assert _has_variable_component(argument) is dynamic


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Physical lines joined across trailing backslashes, numbered by the first."""
    lines: list[tuple[int, str]] = []
    start, pending = 0, ""
    for number, line in enumerate(text.splitlines(), 1):
        start = start or number
        if line.endswith("\\") and not line.lstrip().startswith("#"):
            pending += line[:-1]
            continue
        lines.append((start, pending + line))
        start, pending = 0, ""
    if pending:
        lines.append((start, pending))
    return lines


def _forwarding_wrappers(text: str) -> dict[str, int]:
    """Functions that hand one of their own arguments to the recorder as detail."""
    wrappers: dict[str, int] = {}
    for match in re.finditer(r"^(\w+)\(\)\s*\{\n(.*?)^\}", text, re.M | re.S):
        name, body = match.groups()
        local = dict(re.findall(r"\blocal\s+(\w+)=\"\$\{?([1-9])", body))
        for _, line in _logical_lines(body):
            for detail in _refusal_calls(line):
                direct = re.match(r"\"\$\{?([1-9])", detail)
                named = re.fullmatch(r"\"\$\{?(\w+)\}?\"", detail)
                if direct:
                    wrappers[name] = int(direct.group(1))
                elif named and named.group(1) in local:
                    wrappers[name] = int(local[named.group(1)])
    return wrappers


def _constant_details(text: str) -> list[int]:
    """Line numbers where the recorder is reached with a constant detail."""
    targets = {"hook_record_refusal": 2, **_forwarding_wrappers(text)}
    return [
        number
        for number, line in _logical_lines(text)
        for name, position in targets.items()
        for detail in _refusal_calls(line, name, position)
        if not _has_variable_component(detail)
    ]


def test_refusal_detail_not_constant():
    failures = []
    wrapped = 0
    for path in sorted(HOOKS.rglob("*.sh")):
        text = path.read_text()
        wrapped += bool(_forwarding_wrappers(text))
        failures += [f"{path.name}:{number}" for number in _constant_details(text)]
    assert not failures, failures
    # A parser that stops finding the wrappers would pass on nothing.
    assert wrapped >= 11, wrapped
    assert (
        "uv run pytest tests/hooks/" in (ROOT / ".github/workflows/ci.yml").read_text()
    )


@pytest.mark.parametrize(
    "wrapper",
    [
        '_block() {\n    hook_record_refusal "$1" "$2" || true\n}\n',
        '_stop() {\n    local why="$2"\n    hook_record_refusal "x" "$why"\n}\n',
        '_rec() {\n    hook_record_refusal "$2" "${2%%x*}"\n}\n',
    ],
)
def test_refusal_detail_not_constant_follows_wrappers(wrapper):
    name = wrapper.partition("(")[0]
    constant = f'{wrapper}{name} "reason" \\\n    "a constant detail"\n'
    variable = f'{wrapper}{name} "reason" \\\n    "detail ${{PATH_X}}"\n'
    assert _constant_details(constant), constant
    assert not _constant_details(variable), variable


def test_secret_leak_repeat_refusal_surfaces_pattern(tmp_path):
    # CLI print-row exercises production aggregation, with only its append
    # replaced by stdout. The fourth and later retries cannot disappear.
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "ONEX_HOOK_REFUSAL_STATE_DIR": str(tmp_path / "state"),
    }
    command = [
        sys.executable,
        "-P",
        "-m",
        "omniclaude.nodes.node_hook_refusal_record_effect.handlers.handler_hook_refusal_record",
        "--hooks-lib",
        str(LIB),
        "--guard",
        "subagent_stop_secret_leak_guard.sh",
        "--reason",
        "subagent secret leak guard refused the stop",
        "--detail",
        "pattern=github-pat line=2",
        "--session-id",
        "session-one",
        "--print-row",
    ]
    rows = [
        subprocess.run(
            command, env=env, text=True, capture_output=True, timeout=10, check=True
        ).stdout
        for _ in range(5)
    ]
    assert rows[0]
    assert not rows[1] and not rows[2]
    assert "pattern=github-pat" in rows[3]
    assert "suppressed_since_last_row=2" in rows[3]
    assert "pattern=github-pat" in rows[4]
    # Another session gets its own first refusal and repeat budget.
    command[command.index("session-one")] = "session-two"
    row = subprocess.run(
        command, env=env, text=True, capture_output=True, timeout=10, check=True
    ).stdout
    assert "suppressed_since_last_row=0" in row


@pytest.mark.parametrize(
    ("value", "pattern"),
    [
        ("ghp_" + "Z" * 36, "github-pat"),
        ("AIza" + "Z" * 35, "google-api-key"),
        ("postgres://person:" + "Synthetic9Value" + "@localhost/db", "url-password"),
        ("claim-token=" + "LCT1-4137128-4064", "labelled-secret"),
    ],
)
def test_secret_leak_refusal_detail_names_pattern_and_never_value(
    guard_box, value, pattern
):
    box, _, _ = guard_box
    payload = box.payload()
    payload["last_assistant_message"] = "Safe line\n" + value
    proc, row = run_guard(guard_box, "subagent_stop_secret_leak_guard.sh", payload)
    assert proc.returncode == 2
    assert f"pattern={pattern}" in row
    assert f"pattern={pattern}" in proc.stdout
    assert "line=2" in row
    assert "line=2" in proc.stdout
    assert value not in row + proc.stdout + proc.stderr


def test_diagnostic_failure_keeps_secret_guard_blocked(guard_box):
    box, plugin, _ = guard_box
    # The detail extractor imports its redactor from the named hook library;
    # naming a library without it makes the extraction fail.
    guard_box[2]["HOOKS_LIB"] = str(box.home / "no-such-hooks-lib")
    payload = box.payload()
    payload["last_assistant_message"] = "ghp_" + "Z" * 36
    proc = subprocess.run(
        ["bash", str(plugin / "hooks/scripts/subagent_stop_secret_leak_guard.sh")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=guard_box[2],
        timeout=10,
        check=False,
    )
    assert proc.returncode == 2
    assert json.loads(proc.stdout)["hookSpecificOutput"]["decision"] == "block"


def test_other_guards_keep_hourly_aggregation(tmp_path):
    from tests.hooks.test_refusal_rows_omn18946 import recorder

    rows = []
    for i in range(5):
        verdict = recorder.should_emit(
            "other-guard", now=100 + i, window_seconds=3600, directory=tmp_path
        )
        rows.append(verdict)
        if verdict[0]:
            recorder._commit_emitted(tmp_path / "other-guard.json", 100 + i, False)
    assert rows == [(True, 0)] + [(False, 0)] * 4


_UNBOUND = "AC2: no dod_evidence item in the contracts of OmniNode-ai/repo#7 binds it"


@pytest.mark.parametrize(
    ("description", "extra", "rule"),
    [
        ("- [x] AC2: shipped", {"state": "Done"}, "no_bound_dod_receipt"),
        ("- [x] AC2: " + "a long criterion " * 12, {}, "ac_tick_without_receipt"),
    ],
)
def test_done_flip_refusal_detail_names_rule_and_citation_in_row(
    tmp_path, description, extra, rule
):
    """The ledger row is cut short, so the rule and citation must come first."""
    from plugins.onex.hooks.lib import done_flip_guard
    from plugins.onex.hooks.lib.no_pr_bound_evidence import (
        RepoEvidenceOutcome,
        RepoEvidenceVerdict,
    )

    before = description.replace("[x]", "[ ]")
    decision = done_flip_guard.decide(
        {
            "tool_name": "mcp__linear-server__save_issue",
            "tool_input": {"id": "OMN-20343", "description": description, **extra},
        },
        linear_fetcher=lambda _ticket: {
            "description": description if extra else before
        },
        repo_evidence_probe=lambda *_args: RepoEvidenceVerdict(
            RepoEvidenceOutcome.REFUSED, _UNBOUND
        ),
    )
    assert not decision.allowed
    proc = subprocess.run(
        [
            sys.executable,
            "-P",
            "-m",
            "omniclaude.nodes.node_hook_refusal_record_effect.handlers.handler_hook_refusal_record",
            "--hooks-lib",
            str(LIB),
            "--guard",
            "pre_tool_use_done_flip_guard.sh",
            "--reason",
            "done flip refused without a bound dod receipt",
            "--detail",
            decision.reason,
            "--print-row",
        ],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "ONEX_HOOK_REFUSAL_STATE_DIR": str(tmp_path / "state"),
        },
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )
    assert rule in proc.stdout
    assert "AC2: no dod_evidence item" in proc.stdout
    assert "OmniNode-ai/repo#7" in proc.stdout


@pytest.mark.parametrize(
    ("line", "dynamic"),
    [
        ('hook_record_refusal "r" "$D"', True),
        ('    source x.sh && hook_record_refusal "r" "constant" || true', False),
        ('[[ -n "$x" ]] || hook_record_refusal "r" "constant"', False),
        ('[[ -n "$x" ]]; hook_record_refusal "r" "constant"', False),
        ('source x.sh && hook_record_refusal "r" "${3%%x*}" || true', True),
    ],
)
def test_refusal_detail_not_constant_sees_chained_call(line, dynamic):
    calls = _refusal_calls(line)
    assert len(calls) == 1
    assert _has_variable_component(calls[0]) is dynamic
