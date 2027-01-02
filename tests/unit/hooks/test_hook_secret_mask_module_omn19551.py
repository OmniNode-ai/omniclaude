# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One data file holds the secret mask, and without it nothing passes (OMN-19551).

What these tests guard:

1. without the data file, or with an empty or broken one, no hook event is queued, and one
   line of the log says so, with nothing of the fault's own text (AC6e);
2. in the same state, or when another import fails, the guard of the Bash output withholds
   the output, the guard of a subagent's last message blocks it, and both say what is
   wrong and how to repair it. The same holds for a guard file that is not whole;
3. the plugin needs no package for the mask: beside an older package, and without any,
   ordinary Bash output passes and a subagent may finish;
4. the two copies of the data file and the two lists made of them are the same, no Python
   file holds a pattern of its own, and each rule has the name that the guards print;
5. the appender hands on no value that it could not mask;
6. a hook loads the mask without the whole package, which costs seconds.

Every planted value is made up and put together from parts.
"""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
import venv
from collections.abc import Callable
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[3]
_LIB = Path("plugins/onex/hooks/lib")
_SCRIPTS = Path("plugins/onex/hooks/scripts")
_MASK = Path("plugins/onex/hooks/contracts/secret_mask.json")
_COPY = Path("src/omniclaude/hooks/contracts/secret_mask.json")
_SESSION = "0f0f0f0f-1111-2222-3333-777777777777"
_KEY = "lin" + "_api_" + "Zq7Xw4Kp9" * 5
_CONTROL = "marmaladecontrolword"
#: Stands in the fault itself: a log that quotes the fault would quote this.
_DETAIL = "TEXT_OF_THE_FAULT"
#: What the person reads in every message: what is wrong, and the repair.
_CAUSE, _REPAIR = "secret_mask.json", "install the plugin again"


def _with_a_bad_rule(mask: Path) -> None:
    data = json.loads(mask.read_text(encoding="utf-8"))
    data["rules"][0]["pattern"] = ["{{" + _DETAIL + "}}"]
    mask.write_text(json.dumps(data), encoding="utf-8")


def _with_replacement(text: str | None) -> Callable[[Path], object]:
    """The last rule puts ``text`` in the place of a secret."""

    def fault(mask: Path) -> None:
        data = json.loads(mask.read_text(encoding="utf-8"))
        data["rules"][-1]["replace"] = text
        mask.write_text(json.dumps(data), encoding="utf-8")

    return fault


_FAULTS: dict[str, Callable[[Path], object]] = {
    "missing": Path.unlink,
    "empty": lambda mask: mask.write_text("", encoding="utf-8"),
    "cut_off": lambda mask: mask.write_bytes(mask.read_bytes()[:9000]),
    "no_rules": lambda mask: mask.write_text("{}", encoding="utf-8"),
    "bad_rule": _with_a_bad_rule,
    "replacement_with_an_unknown_group": _with_replacement("\\9***REDACTED***"),
    "no_replacement": _with_replacement(None),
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
    command: list[str], given: object, env: dict[str, str], cwd: Path = _REPO
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        input=json.dumps(given),
        capture_output=True,
        text=True,
        env=env,
        cwd=cwd,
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


def _is_withheld(said: str, cause: str) -> None:
    assert said.startswith("[REDACTED: ") and "output withheld" in said
    assert cause in said and _REPAIR in said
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
    _is_withheld(str(shown()["stdout"]), _CAUSE)


def _keep_until(text: str) -> Callable[[Path], object]:
    """The file ends where ``text`` stood: what is left of it is still valid Python."""

    def fault(guard: Path) -> None:
        source = guard.read_text(encoding="utf-8")
        guard.write_text(source[: source.index(text)], encoding="utf-8")

    return fault


_GUARD_FAULTS: dict[str, Callable[[Path], object]] = {
    "missing": Path.unlink,
    "empty": lambda guard: guard.write_text("", encoding="utf-8"),
    "blank": lambda guard: guard.write_text("\n\n", encoding="utf-8"),
    "comments_only": _keep_until('"""PostToolUse'),
    "cut_off_in_a_function": lambda guard: guard.write_bytes(guard.read_bytes()[:7000]),
    "cut_off_before_main": _keep_until("def main("),
}


@pytest.mark.parametrize("fault", sorted(_GUARD_FAULTS))
def test_without_a_whole_guard_the_bash_output_is_withheld(
    fault: str, tree: Path, tmp_path: Path
) -> None:
    _GUARD_FAULTS[fault](tree / _LIB / "post_tool_use_secret_redact_guard.py")
    response = {"stdout": f"{_CONTROL} {_KEY}", "stderr": ""}
    call = {"tool_name": "Bash", "tool_input": {}, "tool_response": response}
    script = str(tree / _SCRIPTS / "post_tool_use_secret_redact_guard.sh")
    done = _run(["bash", script], call, _env(tree, tmp_path))
    assert done.returncode == 0, done.stderr
    output = json.loads(done.stdout)["hookSpecificOutput"]["updatedToolOutput"]
    _is_withheld(output["stdout"], "the guard did not run")


def test_the_bash_guard_loads_nothing_from_the_working_directory(
    tree: Path, tmp_path: Path
) -> None:
    """A project may hold files with the names of Python's own modules."""
    project = tmp_path / "project"
    project.mkdir()
    for name in ("json", "dataclasses", "secret_redactor"):
        (project / f"{name}.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    response = {"stdout": f"{_CONTROL} {_KEY}", "stderr": ""}
    call = {"tool_name": "Bash", "tool_input": {}, "tool_response": response}
    script = str(tree / _SCRIPTS / "post_tool_use_secret_redact_guard.sh")
    done = _run(["bash", script], call, _env(tree, tmp_path), cwd=project)
    output = json.loads(done.stdout)["hookSpecificOutput"]["updatedToolOutput"]
    assert _CONTROL in output["stdout"]
    assert _KEY not in output["stdout"]


@pytest.mark.parametrize("fault", sorted(_FAULTS))
def test_without_the_mask_a_subagent_message_is_blocked(
    fault: str, tree: Path, tmp_path: Path
) -> None:
    script = str(tree / _SCRIPTS / "subagent_stop_secret_leak_guard.sh")
    event = {"session_id": _SESSION, "hook_event_name": "SubagentStop"}
    event["last_assistant_message"] = f"{_CONTROL}, all tests are green"
    env = _env(tree, tmp_path)

    def verdict() -> tuple[int, str, str]:
        done = _run(["bash", script], event, env)
        assert _CONTROL not in done.stdout
        said = json.loads(done.stdout)["hookSpecificOutput"]
        return done.returncode, said["decision"], said.get("additionalContext", "")

    assert verdict() == (0, "allow", ""), "control: with the mask it passes"
    _FAULTS[fault](tree / _MASK)
    code, decision, said = verdict()
    assert (code, decision) == (2, "block")
    assert _CAUSE in said and _REPAIR in said
    assert _DETAIL not in said
    assert "credential" not in said, "the message itself is not at fault"


def _break_import(tree: Path, name: str) -> None:
    path = tree / _LIB / name
    source = path.read_text(encoding="utf-8")
    assert source.count("\nimport json\n") == 1
    broken = source.replace("\nimport json\n", "\nimport no_such_module_x\n")
    path.write_text(broken, encoding="utf-8")


@pytest.mark.parametrize(
    "name", ["post_tool_use_secret_redact_guard.py", "secret_redactor.py"]
)
@pytest.mark.parametrize(
    "response",
    [
        {"stdout": f"{_CONTROL} {_KEY}", "stderr": "", "interrupted": True},
        {"stdout": "", "stderr": f"{_CONTROL} {_KEY}", "interrupted": True},
        {"output": f"{_CONTROL} {_KEY}", "interrupted": True},
        f"{_CONTROL} {_KEY}",
    ],
    ids=["stdout", "stderr", "output", "text"],
)
def test_when_another_import_fails_the_bash_output_is_withheld(
    response: object, name: str, tree: Path, tmp_path: Path
) -> None:
    _break_import(tree, name)
    call = {"tool_name": "Bash", "tool_input": {}, "tool_response": response}
    script = str(tree / _SCRIPTS / "post_tool_use_secret_redact_guard.sh")
    done = _run(["bash", script], call, _env(tree, tmp_path))
    assert done.returncode == 0, done.stderr
    output = json.loads(done.stdout)["hookSpecificOutput"]["updatedToolOutput"]
    assert output["interrupted"] is isinstance(response, dict)
    assert output["isImage"] is False
    full = (
        "stderr" if isinstance(response, dict) and response.get("stderr") else "stdout"
    )
    _is_withheld(output.pop(full), "secret-scan error")
    assert output.pop("stderr" if full == "stdout" else "stdout") == ""


@pytest.mark.parametrize(
    "name", ["subagent_secret_leak_guard.py", "secret_redactor.py"]
)
def test_when_another_import_fails_a_subagent_message_is_blocked(
    name: str, tree: Path, tmp_path: Path
) -> None:
    _break_import(tree, name)
    event = {"session_id": _SESSION, "last_assistant_message": f"{_CONTROL}, all done"}
    script = str(tree / _SCRIPTS / "subagent_stop_secret_leak_guard.sh")
    done = _run(["bash", script], event, _env(tree, tmp_path))
    said = json.loads(done.stdout)["hookSpecificOutput"]
    assert (done.returncode, said["decision"]) == (2, "block")
    assert _REPAIR in said["additionalContext"]


#: What an older package has beside the plugin: the admission handler, and no mask.
_ADMISSION = Path("src/omniclaude/handlers/handler_hook_local_bus_publish.py")


@pytest.mark.parametrize("package", ["none", "older", "no_pydantic"])
@pytest.mark.parametrize("layout", ["plugin_alone", "cache"])
def test_the_plugin_needs_no_package_for_the_mask(
    layout: str, package: str, tree: Path, tmp_path: Path
) -> None:
    shutil.rmtree(tree / "src")
    plugin = tree / "plugins/onex"
    if layout == "cache":
        plugin = tmp_path / "cache/omninode-tools/onex/9.9.9"
        plugin.parent.mkdir(parents=True)
        (tree / "plugins/onex").rename(plugin)
    env = _env(tree, tmp_path) | {"CLAUDE_PLUGIN_ROOT": str(plugin)}
    del env["PYTHONPATH"]
    extra = tmp_path / "extra"
    extra.mkdir()
    if package == "no_pydantic":
        (extra / "pydantic.py").write_text("raise ImportError('pydantic')\n")
        env["PYTHONPATH"] = str(extra)
    else:
        venv.create(tmp_path / "bare", with_pip=False, symlinks=True)
        env["PLUGIN_PYTHON_BIN"] = str(tmp_path / "bare/bin/python3")
    if package == "older":
        handlers = extra / "omniclaude/handlers"
        handlers.mkdir(parents=True)
        (extra / "omniclaude/__init__.py").write_text("raise ImportError('costly')\n")
        (handlers / "__init__.py").write_text("")
        shutil.copy(_REPO / _ADMISSION, handlers)
        env["PYTHONPATH"] = str(extra)
    python = env["PLUGIN_PYTHON_BIN"]
    probe = _run([python, "-c", "import pydantic"], None, env)
    assert probe.returncode == 1, "control: this Python has no pydantic"

    def bash(text: str) -> str:
        call = {
            "tool_name": "Bash",
            "tool_input": {},
            "tool_response": {"stdout": text},
        }
        script = str(plugin / "hooks/scripts/post_tool_use_secret_redact_guard.sh")
        done = _run(["bash", script], call, env)
        assert done.returncode == 0, done.stderr
        return done.stdout

    assert bash("a plain listing") == "", "normal output passes as it is"
    shown = json.loads(bash(f"{_CONTROL} {_KEY}"))["hookSpecificOutput"]
    assert _CONTROL in shown["updatedToolOutput"]["stdout"]
    assert _KEY not in shown["updatedToolOutput"]["stdout"]

    def stop(text: str) -> int:
        script = str(plugin / "hooks/scripts/subagent_stop_secret_leak_guard.sh")
        event = {"session_id": _SESSION, "last_assistant_message": text}
        return _run(["bash", script], event, env).returncode

    assert (stop("all tests are green"), stop(f"the key is {_KEY}")) == (0, 2)

    journal = tmp_path / "state/hook_emit_journal"
    append = [python, str(plugin / "hooks/lib/hook_emit_append.py")]
    append += ["--event-type", "pr.state.observed", "--journal-dir", str(journal)]
    payload = json.dumps({"session_id": _SESSION, "note": f"{_CONTROL} {_KEY}"})
    done = _run([*append, "--payload", payload], None, env)
    assert done.returncode == 0, done.stderr
    queued = "".join(p.read_text() for p in journal.rglob("*") if p.is_file())
    assert _CONTROL in queued and _KEY not in queued


@pytest.mark.parametrize("gone", ["the_file", "the_name"])
def test_the_appender_never_hands_on_a_value_it_could_not_mask(gone: str) -> None:
    """Called itself: in the whole hook another import fails first and hides this."""
    door = "None" if gone == "the_file" else "types.ModuleType('secret_redactor')"
    code = (
        f"import sys, types\nsys.path.insert(0, {str(_REPO / _LIB)!r})\n"
        f"import hook_emit_append\nsys.modules['secret_redactor'] = {door}\n"
        "try:\n    hook_emit_append.mask_secret_values('x')\n"
        "except ImportError:\n    print('refused')\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert (done.returncode, done.stdout) == (0, "refused\n"), done.stderr


#: The names the guard of a subagent prints, and a person looks up.
_RULE_NAMES = (
    "openai-key",
    "aws-access-key",
    "aws-temporary-key",
    "github-pat",
    "github-fine-grained-pat",
    "linear-key",
    "webhook-secret",
    "slack-token",
    "webhook-address",
    "stripe-key",
    "google-api-key",
    "provider-key",
    "jwt",
    "private-key",
    "bearer-token",
    "basic-auth",
    "url-password",
    "quoted-password",
    "named-password",
    "labelled-secret",
    "secret-assignment",
    "password-flag",
    "secret-flag",
    "setenv-call",
    "plain-secret",
    "env-entry",
    "prose-mix",
    "prose-password",
    "prose-credential",
    "password-sentence",
    "signed-value",
    "signed-sentence",
)


def test_the_two_data_files_are_one_and_its_rules_keep_their_names() -> None:
    plugin, package = ((_REPO / path).read_bytes() for path in (_MASK, _COPY))
    assert plugin == package, "copy the plugin's file over the package's"
    assert tuple(rule["id"] for rule in json.loads(plugin)["rules"]) == _RULE_NAMES


_SAME = {
    "hooks_first": "import secret_redactor\nfrom omniclaude.hooks import schemas\n",
    "package_first": "from omniclaude.hooks import schemas\nimport secret_redactor\n",
}


@pytest.mark.parametrize("order", sorted(_SAME))
def test_the_hooks_and_the_schemas_have_the_same_patterns(order: str) -> None:
    code = (
        f"import sys\nsys.path.insert(0, {str(_REPO / _LIB)!r})\n{_SAME[order]}"
        "import subagent_secret_leak_guard as guard\n"
        "one = secret_redactor.SECRET_PATTERNS\n"
        "shape = lambda rules: [(p.pattern, p.flags, mark) for p, mark in rules]\n"
        "assert shape(schemas._SECRET_PATTERNS) == shape(one)\n"
        "assert guard.PATTERN_IDS == secret_redactor.PATTERN_IDS\n"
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
    """Each Python file compiles what it read, and nothing it holds itself."""
    for path in (_LIB / "secret_redactor.py", Path("src/omniclaude/hooks/schemas.py")):
        source = (_REPO / path).read_text(encoding="utf-8")
        calls = [
            n
            for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call) and ast.unparse(n.func).startswith("re.")
        ]
        names = sorted(ast.unparse(n.func) for n in calls)
        assert names == ["re.compile", "re.sub"], f"{path}: one reader of the file"
        (made,) = [n for n in calls if ast.unparse(n.func) == "re.compile"]
        assert not isinstance(made.args[0], (ast.Constant, ast.BinOp, ast.JoinedStr))
    assert not (_REPO / "src/omniclaude/handlers/secret_mask.py").exists()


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
    assert done.stdout.strip() == "['secret_redactor']"
