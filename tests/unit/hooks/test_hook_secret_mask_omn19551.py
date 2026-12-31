# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Keys and passwords are masked before a hook event is queued (OMN-19551 AC6).

The operator's yes of 2026-12-31 (group DM), for keys and passwords only, changes rulings
2026-10-15T04:24:42Z and 2026-12-06T22:19:23Z: everything else stays in full.

The failures these tests catch, each seen on the code before the change:

1. a key or password in a prompt, a tool input, a tool result or a reply reaches the
   local queue, and through its hard link the cloud queue (AC6a);
2. a key that lies across two content chunks is whole again once they are joined, or
   the masked chunks no longer add up to their ``content_sha256`` (AC6b);
3. a private key loses only its header line and its body is queued (AC6c);
4. the mask rewrites text that holds no key (AC6d);
5. a fault in the mask lets the event through, or prints the value (AC6e);
6. a long text makes the mask run past the hook's time budget (AC6g).

Every planted value is made up and put together from parts, so no key-shaped literal
sits in this file.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[3]
_HOOKS = _REPO / "plugins" / "onex" / "hooks"
_LIB = _HOOKS / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import hook_claude_capture as claude_mod  # noqa: E402
import hook_content_capture as content_mod  # noqa: E402
import hook_emit_append as appender  # noqa: E402
import hook_emit_bounded as bounded  # noqa: E402
import hook_emit_health as health  # noqa: E402
import hook_emit_journal as journal  # noqa: E402
import secret_redactor  # noqa: E402

from omniclaude.hooks import schemas  # noqa: E402
from omniclaude.hooks.capture_redaction import load_contract  # noqa: E402
from omniclaude.hooks.topics import TopicBase  # noqa: E402

pytestmark = pytest.mark.unit

SESSION = "0f0f0f0f-1111-2222-3333-555555555555"
CONTROL = "marmaladecontrolword"
MARK = "***REDACTED***"
_AN = "Zq7" + "Xw4Kp9" * 20  # made-up letters and digits

#: Values with a known shape: masked wherever they stand, with no label.
KEYS = {
    "openrouter": "sk-" + "or-v1-" + "0a1b2c3d" * 8,
    "anthropic": "sk-" + "ant-api03-" + _AN[:60] + "-" + _AN[:24] + "_AA",
    "openai_project": "sk-" + "proj-" + _AN[:40] + "_" + _AN[:40],
    "openai_service": "sk-" + "svcacct-" + _AN[:50],
    "openai_classic": "sk-" + _AN[:48],
    "github_ghp": "gh" + "p_" + _AN[:36],
    "github_gho": "gh" + "o_" + _AN[:36],
    "github_ghu": "gh" + "u_" + _AN[:36],
    "github_ghs": "gh" + "s_" + _AN[:36],
    "github_ghs_long": "gh" + "s_" + "123456_" + _AN[:50] + "." + _AN[:60],
    "github_ghr": "gh" + "r_" + _AN[:76],
    "github_pat": "github" + "_pat_" + _AN[:22] + "_" + _AN[:59],
    "aws_key_id": "AK" + "IA" + "QWERTYUIOP234567",
    "aws_temporary_key_id": "AS" + "IA" + "QWERTYUIOP234567",
    "linear": "lin" + "_api_" + _AN[:40],
    "webhook_secret": "wh" + "sec_" + _AN[:32],
    "slack_bot": "xo" + "xb-" + "123456789012-" + _AN[:24],
    "slack_app": "xa" + "pp-1-" + "A0123456789-" + _AN[:40],
    "google": "AI" + "za" + _AN[:35],
}

#: ``name -> (text, the part that must not survive)``: values known by their label.
_PW = "Wq7!mZ" + "p@4tLx9"
_PLAIN_PW = "correcthorse" + "batterystaple"
_AWS_SECRET = "wJalr/" + "XUtnFEMI+K7MDENG" + "bPxRfiCYzz4242abcd"
LABELLED = {
    "password_env": (f"export DB_PASSWORD={_PW}", _PW),
    "password_assignment": (f'password = "{_PLAIN_PW}"', _PLAIN_PW),
    "password_json": (f'{{\n  "password": "{_PLAIN_PW}"\n}}', _PLAIN_PW),
    "password_json_escaped": (f'say {{\\"password\\": \\"{_PW}\\"}}', _PW),
    "password_flag": (f"mysql --password {_PW} -e 'select 1'", _PW),
    "password_url": (f"postgres://svc:{_PLAIN_PW}@db:5432/x", _PLAIN_PW),
    "password_url_no_user": (f"redis://:{_PLAIN_PW}@cache:6379", _PLAIN_PW),
    "aws_secret_env": (f"AWS_SECRET_ACCESS_KEY={_AWS_SECRET}", _AWS_SECRET),
    "aws_secret_json": (f'{{\n"SecretAccessKey": "{_AWS_SECRET}"\n}}', _AWS_SECRET),
    "basic_auth_header": (
        "curl -H 'Authorization: Basic " + _AN[:32] + "=='",
        _AN[:32],
    ),
    "api_key_header": ("curl -H 'x-api-key: " + _AN[:32] + "'", _AN[:32]),
}


def _pem_body(lines: int = 24) -> list[str]:
    raw = "".join(
        hashlib.sha256(f"made up {i}".encode()).hexdigest() for i in range(lines)
    )
    return [f"MII{raw[i * 61 : i * 61 + 61]}" for i in range(lines)] + ["Qq9x3Aa7Zz1="]


def _pem(newline: str, *, kind: str = "RSA ", footer: bool = True) -> str:
    label = kind + "PRIVATE" + " KEY"
    lines = [f"-----BEGIN {label}-----", *_pem_body()]
    if footer:
        lines.append(f"-----END {label}-----")
    return newline.join(lines)


# ---------------------------------------------------------------------------
# a queue and a cloud queue of the test's own
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _capture_on(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        content_mod.OPT_OUT_ENV,
        claude_mod.OPT_OUT_ENV,
        journal.CLOUD_SPOOL_ENV,
        # The machine's own workspace decides who may emit; a test asks no machine.
        "OMNI_HOME",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(claude_mod, "lane_grant_pending", lambda: False)


@pytest.fixture
def jdir(tmp_path: Path) -> Path:
    directory = tmp_path / "state" / "hook_emit_journal"
    directory.mkdir(parents=True)
    spool = journal.cloud_spool_dir(directory)
    spool.mkdir()
    (spool / journal.CLOUD_SPOOL_ACCEPTING).touch()
    health.write_status(
        directory.parent / health.STATUS_FILENAME,
        health.ModelDrainerStatus(
            last_cycle_at=1.0,
            last_publish_at=None,
            published_total=0,
            pid=1,
            publishable_event_types=(
                "hook.event",
                "content.captured",
                "prompt.submitted",
                "tool.executed",
            ),
        ),
    )
    return directory


def _files(directory: Path) -> list[Path]:
    return sorted(p for p in directory.rglob("*") if p.is_file())


def _text(directory: Path) -> str:
    """Every file of a directory: as it lies on disk, and with its JSON escapes undone."""
    parts = [p.read_text(encoding="utf-8", errors="replace") for p in _files(directory)]
    whole = "\n".join(parts)
    for _ in range(3):
        parts.append(whole := whole.replace('\\"', '"').replace("\\\\", "\\"))
    return "\n".join(parts)


def _content(directory: Path) -> list[dict[str, Any]]:
    records = [
        dict(e.record.payload)
        for e in journal.list_pending(directory)
        if e.record.event_type == "content.captured"
    ]
    return sorted(records, key=lambda r: r["producer_seq"])


def _capture_prompt(jdir: Path, prompt: str) -> list[dict[str, Any]]:
    content_mod.capture(
        {"session_id": SESSION, "prompt": prompt}, kind="prompt", journal_dir=jdir
    )
    return _content(jdir)


# ---------------------------------------------------------------------------
# AC6a -- the real hook scripts, stdin in, files searched
# ---------------------------------------------------------------------------


def _stdin(surface: str, text: str, structured: dict[str, Any]) -> dict[str, Any]:
    base: dict[str, Any] = {"session_id": SESSION, "cwd": str(_REPO)}
    call = {"tool_name": "Bash", "tool_use_id": "toolu_01MASK", "duration_ms": 1}
    if surface == "prompt":
        return base | {"hook_event_name": "UserPromptSubmit", "prompt": text}
    if surface == "tool_input":
        tool_input = {"command": text, "nested": [structured]}
        return base | call | {"hook_event_name": "PreToolUse", "tool_input": tool_input}
    if surface == "tool_result":
        response = {"stdout": text, "stderr": "", "config": structured}
        return (
            base
            | call
            | {
                "hook_event_name": "PostToolUse",
                "tool_input": {"command": text},
                "tool_response": response,
            }
        )
    return base | {
        "hook_event_name": "Stop",
        "stop_hook_active": False,
        "last_assistant_message": text,
    }


#: surface -> (scripts that queue it, how many hook.event and content records it makes)
_SURFACES = {
    "prompt": (("user_prompt_submit_bus_mirror.sh",), 1, 1),
    "tool_input": (("claude_hook_capture.sh",), 1, 0),
    "tool_result": (("claude_hook_capture.sh", "post_tool_use_bus_mirror.sh"), 1, 2),
    "assistant_reply": (("claude_hook_capture.sh", "stop_content_capture.sh"), 1, 1),
}


def _run_script(script: str, stdin: dict[str, Any], jdir: Path) -> None:
    home = jdir.parent.parent / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ONEX_", "KAFKA"))}
    env.pop("OMNI_HOME", None)
    env |= {
        # An empty home: common.sh sources ~/.omnibase/.env, and no test reads one.
        "HOME": str(home),
        "CLAUDE_PROJECT_DIR": str(_REPO),
        "OMNICLAUDE_MODE": "full",
        "ONEX_STATE_DIR": str(jdir.parent),
        "ONEX_HOOK_EMIT_JOURNAL_DIR": str(jdir),
        "ONEX_EMIT_ALARM_CMD": "/usr/bin/true",
        "ONEX_EMIT_EPISODE_MARKER": str(jdir.parent / "episode"),
        "PLUGIN_PYTHON_BIN": sys.executable,
    }
    done = subprocess.run(
        ["bash", str(_HOOKS / "scripts" / script)],
        input=json.dumps(stdin),
        capture_output=True,
        text=True,
        cwd=_REPO,
        env=env,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def _wait_for(jdir: Path, events: int, contents: int) -> None:
    """The emits are detached: wait for the records, never for a fixed time."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        types = [e.record.event_type for e in journal.list_pending(jdir)]
        if (
            types.count("hook.event") >= events
            and types.count("content.captured") >= contents
        ):
            return
        time.sleep(0.1)
    logs = _text(jdir.parent / "hooks") if (jdir.parent / "hooks").exists() else ""
    raise AssertionError(f"the hooks queued only {types}: {logs[-2000:]}")


@pytest.mark.parametrize("surface", sorted(_SURFACES))
def test_no_key_or_password_reaches_the_queue_or_the_cloud_queue(
    surface: str, jdir: Path
) -> None:
    text = "\n".join(
        [CONTROL]
        + [f"then use {value} for it" for value in KEYS.values()]
        + [line for line, _ in LABELLED.values()]
        + [_pem("\n"), "the end"]
    )
    # Values whose only label is the name of the field that holds them.
    field_password, field_token = "tr0ub4dor" + "Fieldpw", "Field" + "Tok3n" + _AN[:20]
    structured = {"password": field_password, "auth": {"access_token": field_token}}
    scripts, events, contents = _SURFACES[surface]

    for script in scripts:
        _run_script(script, _stdin(surface, text, structured), jdir)
    _wait_for(jdir, events, contents)

    planted = (
        KEYS
        | {k: v for k, (_, v) in LABELLED.items()}
        | {"private_key": _pem_body()[3]}
    )
    if surface in ("tool_input", "tool_result"):
        planted |= {"field_password": field_password, "field_token": field_token}
    spool = journal.cloud_spool_dir(jdir)
    for place in (jdir, spool, jdir.parent):
        found = _text(place)
        assert CONTROL in found, f"control: nothing was searched in {place}"
        assert "the end" in found
        leaked = sorted(name for name, value in planted.items() if value in found)
        assert leaked == [], f"{surface}: in {place.name}"


@pytest.mark.parametrize("name", sorted(KEYS))
@pytest.mark.parametrize(
    "around",
    [
        "{}",
        "see {}.",
        "a\\n{}\\nb",
        "\x1b[32m{}\x1b[0m",
        "({})",
        "x={};",
        '{{"k":"{}"}}',
    ],
    ids=["bare", "sentence", "written_newline", "colour", "brackets", "shell", "json"],
)
def test_each_key_type_is_masked_in_each_setting(name: str, around: str) -> None:
    """A written newline or a colour code ends in a letter and hides a word boundary."""
    value = KEYS[name]
    masked = secret_redactor.redact_secrets(around.format(value))
    assert MARK in masked
    assert value[12:] not in masked


@pytest.mark.parametrize("name", sorted(LABELLED))
def test_each_labelled_form_is_masked(name: str) -> None:
    text, value = LABELLED[name]
    masked = secret_redactor.redact_secrets(text)
    assert value not in masked
    assert MARK in masked
    if name in ("password_json", "aws_secret_json"):
        assert list(json.loads(masked).values()) == [MARK], "still JSON, quotes kept"


def test_the_two_pattern_lists_are_equal() -> None:
    def shape(patterns: Any) -> list[tuple[str, int, str]]:
        return [(p.pattern, p.flags, r) for p, r in patterns]

    assert shape(schemas._SECRET_PATTERNS) == shape(secret_redactor.SECRET_PATTERNS)


def test_a_payload_given_to_the_append_command_is_masked(jdir: Path) -> None:
    """The last gate: a caller that masks nothing itself, a key in a dict name too."""
    payload = {
        "session_id": SESSION,
        "note": CONTROL,
        "deep": [{"x": KEYS["linear"]}],
        KEYS["github_ghs"]: 1,
    }
    argv = ["--event-type", "tool.executed", "--payload", json.dumps(payload)]
    argv += ["--journal-dir", str(jdir), "--correlation-id", SESSION]
    assert appender.main(argv) == 0
    found = _text(jdir)
    assert CONTROL in found
    assert KEYS["linear"] not in found
    assert KEYS["github_ghs"] not in found


def test_a_payload_is_masked_before_it_is_encrypted(
    jdir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the seal nobody on this machine can see a key in it, nor mask it."""
    clear: list[str] = []
    cipher = "AK" + "IA" + "Q" * 16 + "/+=="  # a ciphertext may look like a key

    def seal(_payload_class: str, payload: dict[str, Any]) -> dict[str, Any]:
        clear.append(json.dumps(payload))
        lineage = {"session_id": SESSION, "turn_id": None, "agent_id": None}
        sealed = {"session_id": SESSION, "lineage": lineage}
        return sealed | {"payload_encryption": {"ciphertext": cipher}}

    monkeypatch.setattr(content_mod, "payload_sealer", lambda **_: seal)
    hook = _stdin("tool_input", f"{CONTROL} {KEYS['linear']}", {})
    content_mod.capture(hook, kind="tool", journal_dir=jdir)
    claude_mod.capture(hook, journal_dir=jdir)

    assert len(clear) == 2
    assert all(CONTROL in text and KEYS["linear"] not in text for text in clear)
    sealed = [
        e.record.payload["payload_encryption"] for e in journal.list_pending(jdir)
    ]
    assert sealed == [{"ciphertext": cipher}] * 2, "the ciphertext is left alone"


def test_a_key_at_the_cut_of_an_agent_description_leaves_no_piece(
    jdir: Path, tmp_path: Path
) -> None:
    """The event keeps 200 characters of it: cut first, a piece too short to match stays."""
    transcript = tmp_path / "agent-a1.jsonl"
    sidecar: dict[str, Any] = {"agentType": "x", "model": "m", "spawnDepth": 1}
    sidecar |= {"toolUseId": "toolu_01", "requestNonInteractive": False}
    sidecar["requestShape"] = "foreground"
    sidecar["description"] = "d" * 180 + " " + KEYS["linear"]
    transcript.with_name("agent-a1.meta.json").write_text(json.dumps(sidecar))
    hook = _stdin("tool_input", CONTROL, {})
    hook |= {"agent_id": "a1", "agent_type": "x", "transcript_path": str(transcript)}
    assert claude_mod.capture(hook, journal_dir=jdir) == 1
    found = _text(jdir)
    assert "d" * 180 in found
    assert KEYS["linear"][:12] not in found


# ---------------------------------------------------------------------------
# AC6b -- a key across a chunk border
# ---------------------------------------------------------------------------


def _chunk_chars() -> int:
    policy = load_contract().topics[TopicBase.CONTENT_CAPTURED.value].content_policy
    assert policy is not None
    return int(policy.chunk_chars)


@pytest.mark.parametrize("before", [1, 5, 12, 20, 40, 70])
@pytest.mark.parametrize("form", ["key", "labelled"])
def test_a_key_across_a_chunk_border_is_masked(
    jdir: Path, before: int, form: str
) -> None:
    key = KEYS["openrouter"]
    planted = key if form == "key" else f"DB_PASSWORD={key}"
    expected = "sk-" + MARK if form == "key" else f"DB_PASSWORD={MARK}"
    head = "a" * (_chunk_chars() - before - 1) + " "
    tail = " the words after it " + "b" * 50

    records = _capture_prompt(jdir, head + planted + tail)

    assert len(records) >= 2, "control: the text was cut"
    joined = "".join(r["content"] for r in records)
    assert joined == head + expected + tail
    assert {r["content_sha256"] for r in records} == {
        hashlib.sha256(joined.encode("utf-8")).hexdigest()
    }
    assert {r["original_chars"] for r in records} == {len(joined)}


@pytest.mark.parametrize("before", range(1, 34, 3))
def test_a_piece_of_a_masked_text_is_not_masked_again(jdir: Path, before: int) -> None:
    """A cut can leave ``password=***REDA`` or ``token=self.conf``: masking the piece
    again would change it, and the joined text would no longer match its sha256."""
    planted = f"password={_PLAIN_PW} token=self.config.value end"
    masked = f"password={MARK} token=self.config.value end"
    head = "a" * (_chunk_chars() - before - 1) + " "
    records = _capture_prompt(jdir, head + planted)
    joined = "".join(r["content"] for r in records)
    assert joined == head + masked
    assert {r["content_sha256"] for r in records} == {
        hashlib.sha256(joined.encode("utf-8")).hexdigest()
    }


# ---------------------------------------------------------------------------
# AC6c -- the whole body of a private key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
@pytest.mark.parametrize("kind", ["RSA ", "", "OPENSSH ", "EC ", "ENCRYPTED "])
@pytest.mark.parametrize(
    "newline",
    ["\n", "\r\n", "\\n", "\\\\n", "\n    ", '\\n"\n"', "\n+", "\n   12\t"],
    ids=[
        "real",
        "crlf",
        "written",
        "written_twice",
        "indented",
        "strings",
        "diff",
        "numbered",
    ],
)
def test_the_whole_private_key_body_is_masked(
    jdir: Path, newline: str, kind: str, footer: bool
) -> None:
    text = (
        f"{CONTROL}\n" + _pem(newline, kind=kind, footer=footer) + "\n\nThe text after."
    )
    (record,) = _capture_prompt(jdir, text)
    content = record["content"]
    assert [line for line in _pem_body() if line in content] == []
    assert content.startswith(CONTROL)
    assert content.endswith("\n\nThe text after.")


def test_a_private_key_header_alone_does_not_eat_the_document(jdir: Path) -> None:
    label = "PRIVATE" + " KEY"
    text = (
        f"A key file starts with -----BEGIN {label}----- and then its lines.\n"
        "See docs/security/key-handling.md for the rest.\n" + "Plain words. " * 3000
    )
    (record,) = _capture_prompt(jdir, text)
    assert record["content"] == text.replace(
        f"-----BEGIN {label}-----", f"-----BEGIN {MARK} {label}-----"
    )


# ---------------------------------------------------------------------------
# AC6d -- text with no key is queued byte for byte
# ---------------------------------------------------------------------------

_ORDINARY = {
    "ids": f"session {SESSION}, tool toolu_01AbCdEfGhIjKlMnOpQrStUv, run 28817263512",
    "commit": "at 2127ff44627053d14b9266680a33c244fa62ad0e, sha256:" + "9f" * 32,
    "paths": "edit omniclaude/plugins/onex/hooks/lib/hook_emit_append.py:142",
    "code_call": "password = get_password()\ntoken = os.environ.get('X')\n",
    "code_field": "db_password = load_password(path)\napi_key = settings.provider.api_key\n",
    "code_env": 'export DB_PASSWORD="$DB_PASSWORD"\nmysql --password "$DB_PASSWORD"\n'
    "curl -H 'x-api-key: $ZAI_API_KEY' -H \"x-api-key: ${key_of_mine}\"\npassword=$(cat pw)\n",
    "prose": "The token budget: each token counts. A password is required to log in.",
    "prose_newline": "Say the token:\nsomething-else follows on the next line",
    "json": '{"url":"http://localhost:8080","email":"me@example.com","token_count":12}',
    "json_pretty": '{\n  "max_tokens": 4096,\n  "auth": "required",\n  "ok": true\n}',
    "kebab": "task-or-something-with-a-long-name, sk-learn-like-names, disk-proj-one",
    "unicode": "na\u00efve \u2192 \U0001f600 \\u0041 \\n \t end\u2028",
    "region": "ASIAPACIFICREGIONALTEAMNAME and asia-south1-docker.pkg.dev/x/y",
    "deep_brackets": "[" * 200_000,
}


@pytest.mark.parametrize("name", sorted(_ORDINARY))
def test_text_with_no_key_is_queued_byte_for_byte(name: str, jdir: Path) -> None:
    text = _ORDINARY[name]
    tool_input = {"command": text, "timeout": 5, "list": [1.5, None, True, text]}
    hook = {
        "session_id": SESSION,
        "hook_event_name": "PreToolUse",
        "tool_name": "Bash",
        "tool_use_id": "toolu_01PLAIN",
        "cwd": str(_REPO),
        "tool_input": tool_input,
    }
    chunks = _capture_prompt(jdir, text)
    assert "".join(c["content"] for c in chunks).encode() == text.encode()

    before = len(journal.list_pending(jdir))
    content_mod.capture(hook, kind="tool", journal_dir=jdir)
    assert claude_mod.capture(hook, journal_dir=jdir) == 1
    records = [e.record for e in journal.list_pending(jdir)[before:]]
    queued = [r.payload for r in records if r.event_type == "content.captured"]
    joined = "".join(str(r["content"]) for r in queued)
    as_sent = json.dumps(tool_input, ensure_ascii=False, sort_keys=True)
    assert joined.encode() == as_sent.encode()
    assert all(r["command"] == text for r in queued)
    (event,) = [r.payload for r in records if r.event_type == "hook.event"]
    (ref,) = event["content_refs"]  # type: ignore[misc,attr-defined]
    canonical = json.dumps(
        tool_input, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert ref["value"].encode() == canonical.encode()
    assert ref["length"] == len(canonical)


def test_the_reference_length_is_the_length_of_the_masked_value(jdir: Path) -> None:
    hook = {
        "session_id": SESSION,
        "hook_event_name": "UserPromptSubmit",
        "prompt": f"use {KEYS['anthropic']} now",
    }
    assert claude_mod.capture(hook, journal_dir=jdir) == 1
    (entry,) = journal.list_pending(jdir)
    (ref,) = entry.record.payload["content_refs"]  # type: ignore[misc]
    assert ref["value"] == f"use sk-{MARK} now"
    assert ref["length"] == len(ref["value"])


# ---------------------------------------------------------------------------
# AC6e -- the mask itself fails
# ---------------------------------------------------------------------------

_BROKEN = """

class _Broken:
    def sub(self, _replacement, text):
        raise ValueError("cannot mask " + text)


SECRET_PATTERNS[:] = [(_Broken(), "")]
"""


@pytest.mark.parametrize("writer", ["append", "content", "hook_event"])
def test_a_fault_in_the_mask_queues_nothing_and_names_no_value(
    writer: str, jdir: Path, tmp_path: Path
) -> None:
    """The shipped writers under the shipped runner, with a pattern that raises."""
    lib = tmp_path / "plugin" / "onex" / "hooks" / "lib"
    shutil.copytree(_LIB, lib, ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(_HOOKS / "contracts", lib.parent / "contracts")
    value = KEYS["linear"]
    hook = {"session_id": SESSION, "hook_event_name": "UserPromptSubmit"}
    hook["prompt"] = f"use {value}"
    tail = ["--journal-dir", str(jdir)]
    command = {
        "append": [
            "hook_emit_append.py",
            "--event-type",
            "prompt.submitted",
            "--payload",
            json.dumps(hook),
        ],
        "content": ["hook_content_capture.py", "--kind", "prompt"],
        "hook_event": ["hook_claude_capture.py"],
    }[writer]
    log = tmp_path / "hook.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith("ONEX_")}
    env |= {
        "HOME": str(tmp_path),
        "ONEX_STATE_DIR": str(jdir.parent),
        "ONEX_EMIT_ALARM_CMD": "/usr/bin/true",
        "ONEX_EMIT_EPISODE_MARKER": str(tmp_path / "episode"),
    }

    def run() -> subprocess.CompletedProcess[str]:
        writer_cmd = [sys.executable, str(lib / command[0]), *command[1:], *tail]
        runner = [sys.executable, str(lib / "hook_emit_bounded.py")]
        return subprocess.run(
            [*runner, "--label", "x", "--log", str(log), "--", *writer_cmd],
            input=json.dumps(hook),
            capture_output=True,
            text=True,
            env=env,
            timeout=120,
            check=False,
        )

    assert run().returncode == 0
    control = journal.list_pending(jdir)
    assert len(control) == 1, "control: with a working mask the event is queued"

    with (lib / "secret_redactor.py").open("a", encoding="utf-8") as handle:
        handle.write(_BROKEN)
    done = run()

    assert done.returncode == 0, "the hook goes on, as for any event not journalled"
    assert len(journal.list_pending(jdir)) == 1, "nothing more was queued"
    said = done.stderr + log.read_text(encoding="utf-8")
    assert "SecretMaskError" in said
    assert done.stderr.count("NOT journalled") <= 1
    assert value not in said
    assert "use lin" not in said


# ---------------------------------------------------------------------------
# AC6g -- 1 MB inside the hook's time
# ---------------------------------------------------------------------------

_MB = 1_000_000


def _long_texts() -> dict[str, str]:
    def fill(piece: str) -> str:
        return (piece * (_MB // len(piece) + 1))[:_MB]

    header = "-----BEGIN PRIVATE" + " KEY-----"
    return {
        "ordinary": fill("The quick brown fox reads src/a/b.py and token counts. "),
        "code": fill("def f(token: str) -> str:\n    return self.config.token\n"),
        "one_word": "a" * _MB,
        "hex": fill("0123456789abcdef"),
        "labels_in_one_word": fill("token"),
        "labels": fill("token password secret "),
        "label_then_blanks": "password" + " " * _MB,
        "jwt_starts": fill("eyJ-"),
        "url_starts": fill("://a:b"),
        "key_starts": fill("sk-or-"),
        "keys": fill(KEYS["anthropic"] + " "),
        "header_then_prose": header + fill("\nplain words follow here"),
        "header_then_base64": header + fill("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo"),
        "headers": fill(header + " "),
        "brackets": "[" * _MB,
    }


@pytest.mark.parametrize("name", sorted(_long_texts()))
def test_one_megabyte_is_masked_well_inside_the_hook_budget(name: str) -> None:
    text = _long_texts()[name]
    start = time.process_time()
    secret_redactor.mask_secret_values({"tool_response": {"stdout": text}})
    spent = time.process_time() - start
    print(f"AC6g {name}: {spent:.2f}s")
    # A tenth of the budget: one capture masks a text at most a few times.
    assert spent < bounded.DEFAULT_BUDGET_S / 10


def test_a_one_megabyte_tool_result_is_captured_inside_the_hook_budget(
    jdir: Path,
) -> None:
    stdin = _stdin("tool_result", CONTROL + _long_texts()["ordinary"], {})
    start = time.monotonic()
    for script in _SURFACES["tool_result"][0]:
        _run_script(script, stdin, jdir)
    _wait_for(jdir, 1, 3)
    spent = time.monotonic() - start
    print(f"AC6g whole capture of 1 MB: {spent:.2f}s")
    assert spent < bounded.DEFAULT_BUDGET_S
