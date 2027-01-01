# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One module holds the secret mask, and a machine without it queues nothing (OMN-19551).

The failures these tests catch:

1. the module is missing, broken or cut off, and a hook event is queued all the same, or
   the log says nothing, or says it with a part of the fault's own text (AC6e);
2. in the same state the guard of the Bash output passes the output on as it is, or the
   guard of a subagent's last message lets the message through;
3. the hooks and ``omniclaude.hooks.schemas`` hold two pattern lists again, which can
   differ;
4. loading the mask on a hook imports the whole package, which costs seconds.

Every planted value is made up and put together from parts.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
_LIB = Path("plugins/onex/hooks/lib")
_SCRIPTS = Path("plugins/onex/hooks/scripts")
_MASK = Path("src/omniclaude/handlers/secret_mask.py")
_SESSION = "0f0f0f0f-1111-2222-3333-777777777777"
_KEY = "lin" + "_api_" + "Zq7Xw4Kp9" * 5
_CONTROL = "marmaladecontrolword"
#: Stands in the fault itself: a log that quotes the fault would quote this.
_DETAIL = "text-of-the-fault"

_FAULTS: dict[str, Callable[[Path], object]] = {
    "missing": Path.unlink,
    "no_python": lambda mask: mask.write_text(f"def ({_DETAIL}\n", encoding="utf-8"),
    "raises": lambda mask: mask.write_text(
        f"raise ValueError({_DETAIL!r})\n", encoding="utf-8"
    ),
    "cut_off": lambda mask: mask.write_text("", encoding="utf-8"),
}


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A copy of what the hooks run from, laid out as in a checkout."""
    root = tmp_path / "checkout"
    skip = shutil.ignore_patterns("__pycache__")
    for part in ("plugins/onex/hooks", "plugins/onex/lib", "src/omniclaude"):
        shutil.copytree(_REPO / part, root / part, ignore=skip)
    return root


def _env(tree: Path, tmp_path: Path) -> dict[str, str]:
    drop = ("ONEX_", "OMNI", "CLAUDE", "PLUGIN", "KAFKA")
    env = {k: v for k, v in os.environ.items() if not k.startswith(drop)}
    return env | {
        "HOME": str(tmp_path),
        # Before the installed package, so that the copy is the only one found.
        "PYTHONPATH": str(tree / "src"),
        "PLUGIN_PYTHON_BIN": sys.executable,
        "CLAUDE_PLUGIN_ROOT": str(tree / "plugins/onex"),
        "CLAUDE_PROJECT_DIR": str(_REPO),
        "OMNICLAUDE_MODE": "full",
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "ONEX_EMIT_ALARM_CMD": "/usr/bin/true",
        "ONEX_EMIT_EPISODE_MARKER": str(tmp_path / "episode"),
    }


def _run(
    command: list[str], given: object, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        input=json.dumps(given),
        capture_output=True,
        text=True,
        env=env,
        cwd=_REPO,
        timeout=120,
        check=False,
    )


_READY = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hook_emit_health as health
state = Path(sys.argv[2])
(state / "hook_emit_journal").mkdir(parents=True)
health.write_status(state / health.STATUS_FILENAME, health.ModelDrainerStatus(
    last_cycle_at=1.0, last_publish_at=None, published_total=0, pid=1,
    publishable_event_types=("hook.event", "content.captured", "prompt.submitted")))
"""


@pytest.mark.parametrize("fault", sorted(_FAULTS))
@pytest.mark.parametrize("writer", ["append", "content", "hook_event"])
def test_without_the_mask_nothing_is_queued_and_one_line_says_so(
    writer: str, fault: str, tree: Path, tmp_path: Path
) -> None:
    lib, state, log = tree / _LIB, tmp_path / "state", tmp_path / "hook.log"
    env = _env(tree, tmp_path)
    ready = _run([sys.executable, "-c", _READY, str(lib), str(state)], None, env)
    assert ready.returncode == 0, ready.stderr
    hook = {
        "session_id": _SESSION,
        "hook_event_name": "UserPromptSubmit",
        "prompt": f"{_CONTROL} use {_KEY}",
    }
    command = {
        "append": ["hook_emit_append.py", "--event-type", "prompt.submitted"]
        + ["--payload", json.dumps(hook)],
        "content": ["hook_content_capture.py", "--kind", "prompt"],
        "hook_event": ["hook_claude_capture.py"],
    }[writer]
    journal = state / "hook_emit_journal"
    bounded = [sys.executable, str(lib / "hook_emit_bounded.py"), "--label", "x"]
    bounded += ["--log", str(log), "--", sys.executable, str(lib / command[0])]
    bounded += [*command[1:], "--journal-dir", str(journal)]

    def queued() -> str:
        files = [p for p in state.rglob("*") if p.is_file()]
        return "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in files)

    assert _run(bounded, hook, env).returncode == 0
    control = queued()
    assert control.count(_CONTROL) >= 1, "control: with the mask the event is queued"
    assert _KEY not in control

    _FAULTS[fault](tree / _MASK)
    done = _run(bounded, hook, env)

    assert done.returncode == 0, "the hook goes on, as for any event not journalled"
    assert queued().count(_CONTROL) == control.count(_CONTROL), "one more was queued"
    said = done.stderr + log.read_text(encoding="utf-8")
    (line,) = [x for x in done.stderr.splitlines() if "NOT journalled" in x]
    assert "SecretMaskNotLoadedError" in line
    assert "Traceback" not in said
    for hidden in (_KEY, _CONTROL, _DETAIL):
        assert hidden not in said


@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_without_the_mask_the_bash_output_is_withheld(
    fault: str, tree: Path, tmp_path: Path
) -> None:
    script = str(tree / _SCRIPTS / "post_tool_use_secret_redact_guard.sh")
    response = {"stdout": f"{_CONTROL} {_KEY}", "stderr": "", "interrupted": True}
    call = {"tool_name": "Bash", "tool_input": {}, "tool_response": response}
    env = _env(tree, tmp_path)

    def shown() -> dict[str, object]:
        done = _run(["bash", script], call, env)
        assert done.returncode == 0, done.stderr
        output = json.loads(done.stdout)["hookSpecificOutput"]["updatedToolOutput"]
        assert output["interrupted"] is True
        return dict(output)

    control = str(shown()["stdout"])
    assert _CONTROL in control, "control: with the mask only the key goes"
    assert _KEY not in control

    _FAULTS[fault](tree / _MASK)
    assert shown()["stdout"] == "[REDACTED: secret-scan error, output withheld]"


@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_without_the_mask_a_subagent_message_is_blocked(
    fault: str, tree: Path, tmp_path: Path
) -> None:
    script = str(tree / _SCRIPTS / "subagent_stop_secret_leak_guard.sh")
    event = {"session_id": _SESSION, "hook_event_name": "SubagentStop"}
    event["last_assistant_message"] = f"{_CONTROL}, all tests are green"
    env = _env(tree, tmp_path)

    def verdict() -> tuple[int, str]:
        done = _run(["bash", script], event, env)
        assert _CONTROL not in done.stdout
        return done.returncode, json.loads(done.stdout)["hookSpecificOutput"][
            "decision"
        ]

    assert verdict() == (0, "allow"), "control: with the mask a clean message passes"
    _FAULTS[fault](tree / _MASK)
    assert verdict() == (2, "block")


_SAME = {
    "hooks_first": "import secret_redactor\nfrom omniclaude.hooks import schemas\n",
    "package_first": "from omniclaude.hooks import schemas\nimport secret_redactor\n",
}


@pytest.mark.parametrize("order", sorted(_SAME))
def test_the_hooks_and_the_schemas_share_one_pattern_list(order: str) -> None:
    code = (
        f"import sys\nsys.path.insert(0, {str(_REPO / _LIB)!r})\n{_SAME[order]}"
        "import subagent_secret_leak_guard as guard\n"
        "one = secret_redactor.SECRET_PATTERNS\n"
        "assert schemas._SECRET_PATTERNS is one and guard.SECRET_PATTERNS is one\n"
        "assert len(one) == len(secret_redactor.PATTERN_IDS) > 25\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_the_patterns_are_written_down_once() -> None:
    """The mark of a key behind ``sk-`` stands in every copy of the list."""
    for path in (_LIB / "secret_redactor.py", Path("src/omniclaude/hooks/schemas.py")):
        source = (_REPO / path).read_text(encoding="utf-8")
        calls = [
            ast.unparse(n.func)
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call)
        ]
        assert "re.compile" not in calls, f"{path} compiles a pattern of its own"


def test_a_hook_loads_the_mask_without_the_package() -> None:
    """Importing the package costs seconds on every tool call (OMN-5138, OMN-17224)."""
    code = (
        f"import sys\nsys.path.insert(0, {str(_REPO / _LIB)!r})\n"
        "before = set(sys.modules)\nimport secret_redactor\n"
        "new = {name.partition('.')[0] for name in set(sys.modules) - before}\n"
        "assert secret_redactor.redact_secrets('x') == 'x'\n"
        "assert not [n for n in sys.modules if n == 'omniclaude']\n"
        "print(sorted(new - set(sys.stdlib_module_names)))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "['omniclaude', 'secret_redactor']"
