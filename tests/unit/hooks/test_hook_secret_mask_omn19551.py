# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Keys and passwords are masked before a hook event is queued (OMN-19551 AC6).

What these tests guard:

1. no key or password of a prompt, a tool input, a tool result or a reply is in the local
   queue, or through its hard link in the cloud queue (AC6a);
2. a key across two content chunks is masked, and the chunks add up to their
   ``content_sha256`` (AC6b);
3. the whole body of a private key is masked (AC6c), also when each of its lines is a
   string of its own, as in the ``structuredPatch`` of an Edit or a Write result;
4. text that holds no key stays byte for byte: a name, a type, a path or a word in code,
   also behind a label such as ``token`` or ``authorization`` (AC6d);
5. a fault in the mask queues nothing, and its message names no value (AC6e);
6. a label is known as people write it in chat, in markdown and in code;
7. a value is masked whole, and the text behind it stays;
8. the guard of a subagent's last message blocks each of these forms.

The time limit (AC6g) has its own file, test_hook_secret_mask_time_omn19551.py, and the
forms of each rule have test_hook_secret_mask_rules_omn19551.py.

Every planted value is made up and put together from parts, so no key-shaped literal
sits in this file.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import shutil
import string
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

_REPO = Path(__file__).resolve().parents[3]
_HOOKS = _REPO / "plugins" / "onex" / "hooks"
_LIB = _HOOKS / "lib"
if str(_LIB) not in sys.path:
    sys.path.insert(0, str(_LIB))

import hook_claude_capture as claude_mod
import hook_content_capture as content_mod
import hook_emit_append as appender
import hook_emit_health as health
import hook_emit_journal as journal
import hook_lane_attribution
import secret_redactor
import subagent_secret_leak_guard

from omniclaude.hooks import schemas
from omniclaude.hooks.capture_redaction import load_contract
from omniclaude.hooks.topics import TopicBase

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
    "google_ai_studio": "A" + "Q." + _AN[:50],
    "google_login": "ya" + "29." + _AN[:60],
    "groq": "gs" + "k_" + _AN[:52],
    "xai": "xa" + "i-" + _AN[:80],
    "perplexity": "pp" + "lx-" + _AN[:48],
    "replicate": "r" + "8_" + _AN[:37],
    "nvidia": "nv" + "api-" + _AN[:64],
    "fireworks": "f" + "w_" + _AN[:24],
    "hugging_face": "h" + "f_" + _AN[:34],
    "hopscotch": "ub" + "_live_" + _AN[:32],
    "gitlab": "gl" + "pat-" + _AN[:20],
    "npm": "np" + "m_" + _AN[:36],
    "pypi": "py" + "pi-AgE" + _AN[:80],
    "docker": "dck" + "r_pat_" + _AN[:27],
    "digitalocean": "do" + "p_v1_" + "0a" * 32,
    "databricks": "da" + "pi" + "0a1b2c3d" * 4,
    "vault": "hv" + "s." + _AN[:24],
    "supabase": "sb" + "p_" + "0a1b2c3d" * 5,
    "sendgrid": "S" + "G." + _AN[:22] + "." + _AN[:43],
    "shopify": "sh" + "pat_" + "0a1b2c3d" * 4,
    "notion": "nt" + "n_" + _AN[:46],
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


#: Short values, flags, connection strings, signs and blanks inside a value.
_P2 = "Tr0ub4dor" + "Zebra99"
_SHORT_PW = "Ab3" + "$xY7"
_WORDS_PW = "Corr3ct horse " + "battery staple"
LABELLED |= {
    "short_env": (f"DB_PASSWORD={_SHORT_PW}", _SHORT_PW),
    "short_json": (f'x {{"password": "{_SHORT_PW}"}}', _SHORT_PW),
    "secret_key_env": (f"SECRET_KEY={_P2}", _P2),
    "secret_key_json": (f'x {{"secretKey": "{_P2}"}}', _P2),
    "private_key_name": (f'x {{"private_key": "{_P2}"}}', _P2),
    "encryption_key": (f"ENCRYPTION_KEY={_P2}", _P2),
    "mysql_pwd": (f"MYSQL_PWD={_P2}", _P2),
    "db_pass": (f"DB_PASS={_P2}", _P2),
    "connection_string": (f"Server=x;Uid=sa;Pwd={_P2};Encrypt=yes", _P2),
    "curl_user": (f"curl -s -u admin:{_P2} https://x", _P2),
    "curl_user_long": (f"curl --user 'admin:{_P2}' https://x", _P2),
    "sshpass": (f"sshpass -p {_P2} ssh x", _P2),
    "docker_login": (f"docker login -u me -p {_P2} ghcr.io", _P2),
    "passphrase_flag": (f"gpg --passphrase {_P2} -d x", _P2),
    "flag_in_a_list": (f'x ["--password", "{_P2}"]', _P2),
    "kubernetes_json": (f'x {{"name": "DB_PASSWORD", "value": "{_P2}"}}', _P2),
    "kubernetes_yaml": (f"- name: DB_PASSWORD\n  value: {_P2}", _P2),
    "blanks_json": (f'x {{"password": "{_WORDS_PW}"}}', "battery staple"),
    "blanks_env": (f'export DB_PASSWORD="{_WORDS_PW}"', "battery staple"),
    "quote_inside": (f"password='{_P2}\"tailTail9'", "tailTail9"),
    "quote_inside_json": (f'x {{"password": "{_P2}\\"tailTail9"}}', "tailTail9"),
    "quote_never_closed": (f'x {{"password": "{_P2}', _P2),
    "very_long": (f"password='{_P2 * 200}'", _P2),
    "url_very_long": (f"https://x:{_P2 * 60}@h/x", _P2),
    "url_at": (f"postgres://u:Ab3@{_P2}@h/db", _P2),
    "url_slash": (f"postgres://u:ab/{_P2}@h/db", _P2),
    "url_quote": (f"postgres://u:ab'{_P2}@h/db", _P2),
    "name_and_plain_word": (f"db_password: {_PLAIN_PW}", _PLAIN_PW),
    "comma_inside": (f"password=abc,{_P2}", _P2),
    "authorization_scheme": (f"Authorization: token {_P2}", _P2),
}

#: Labels as people write them in chat, markdown and code.
_K = _AN[:32]
LABELLED |= {
    "two_words": (f"api key: {_K}", _K),
    "two_words_equals": (f"API Key = {_K}", _K),
    "two_words_provider": (f"my OpenAI API key: {_K}", _K),
    "two_words_secret": (f"Secret key: {_K}", _K),
    "two_words_json": (f'x {{"API key": "{_K}"}}', _K),
    "bold_with_colon": (f"- **API key:** {_K}", _K),
    "bold_before_colon": (f"**Token**: {_K}", _K),
    "bold_one_star": (f"*Password:* {_P2}", _P2),
    "bold_password": (f"**Password:** {_P2}", _P2),
    "backticks": (f"**Token:** `{_K}`", _K),
    "backticks_label": (f"`api_key`: `{_K}`", _K),
    "backticks_password": (f"**Password:** `{_P2}`", _P2),
    "sentence_six": ("the password is " + "Dog" + "9xQ", "Dog" + "9xQ"),
    "sentence_eight": ("The password was `" + "hunt" + "er22`.", "hunt" + "er22"),
    "sentence_semicolon": ("the password is " + "Summ;" + "er2026", "er2026"),
    "sentence_hash": ("the password is " + "#Kd8" + "aPz2q", "aPz2q"),
    "sentence_backslash": ("the password is " + "Kd8\\" + "aPz2qW", "aPz2qW"),
    "provider_key": (f"ZAI_KEY={_K}", _K),
    "provider_key_yaml": (f"openai_key: {_K}", _K),
    "square_brackets": (f'os.environ["ZAI_API_KEY"] = "{_K}"', _K),
    "square_brackets_password": (f"os.environ['DB_PASSWORD'] = '{_P2}'", _P2),
    "setenv": (f'monkeypatch.setenv("ZAI_API_KEY", "{_K}")', _K),
    "setenv_password": (f'os.Setenv("DB_PASSWORD", "{_P2}")', _P2),
    "annotated": (f'api_key: str = "{_K}"', _K),
    "annotated_password": (f'password: str | None = "{_P2}"', _P2),
    "dsn_semicolon": ("host=x password=" + "Pa5;" + "woRd9x dbname=z", "woRd9x"),
    "dsn_ampersand": ("host=x password=" + "Pa5&" + "woRd9x dbname=z", "woRd9x"),
    "token_flag": (f"tool --token {_K} run", _K),
    "secret_flag": (f"tool --client-secret '{_K}' run", _K),
    "api_key_flag": (f"tool --api-key {_K} run", _K),
    "discord_webhook": (
        "https://discord.com/api/webhooks/123456789012345678/" + _AN[:68],
        _AN[:68],
    ),
}

#: Base64 in a sentence, plain words in backticks, and setenv calls.
_B64 = "Zr7kTq29mB4x" + "/" + "Lw8pXc4Vn6Bd3" + "+" + "Hs5Jf"
LABELLED |= {
    "sentence_base64": (f"the secret is {_B64} ok", _B64[14:]),
    "sentence_base64_backticks": (f"webhook secret was `{_B64}` ok", _B64[14:]),
    "sentence_base64_quotes": (f"my secret is '{_B64}' ok", _B64[14:]),
    "backticks_word": (f"DB_PASSWORD=`{_PLAIN_PW}`", _PLAIN_PW),
    "backticks_word_colon": (f"DB_PASSWORD:`{_PLAIN_PW}`", _PLAIN_PW),
    "backticks_word_blanks": (f"- DB_PASSWORD = `{_PLAIN_PW}`", _PLAIN_PW),
    "backticks_word_yaml": (f"db_password: `{_PLAIN_PW}`", _PLAIN_PW),
    "backticks_word_passwd": (f"db_passwd: `{_PLAIN_PW}`", _PLAIN_PW),
    "backticks_word_passphrase": (f"key_passphrase: `{_PLAIN_PW}`", _PLAIN_PW),
}
LABELLED |= {
    f"setenv_{name.lower()}": (f'monkeypatch.setenv("{name}", "{_K}")', _K)
    for name in (
        "AWS_SECRET_ACCESS_KEY",
        "PRIVATE_KEY",
        "ENCRYPTION_KEY",
        "SIGNING_KEY",
        "CREDENTIALS",
        "OPENAI_KEY",
    )
}

#: A value with a sign inside that ends other values, late and early in it.
_LATE = "Kd8aPz2qWx"
_EARLY = "Kd8a"
_REST = "Vn6Bd3Lw8p"
LABELLED |= {
    f"sentence_{label.replace(' ', '_')}_{name}_{where}": (
        f"the {label} is {start}{sign}{_REST} ok",
        _REST,
    )
    for label in ("secret", "token", "api key")
    for name, sign in (("and", "&"), ("bracket", ")"), ("semicolon", ";"))
    for where, start in (("late", _LATE), ("early", _EARLY))
}
LABELLED |= {
    f"equals_{label}_and": (f"{label}={_LATE}&{_REST} ok", _REST)
    for label in ("secret", "api_key", "client_secret")
}

#: A random mix of letters is a key without a digit too, with a sign near its start,
#: or with a "/" inside (base64) in a sentence.
_MIX = {
    "letters": "KmTbxQ" + "ZaPwLqRtYv",
    "sign_first": "!" + "Kd^aP" + "zW%qWxLm",
    "sign_early": "Kd@&" + "zTqW" + "xLmRb^a",
    "base64": "9AKm9" + "/A99Tb+x/" + "ZaPwLqRt9Yv",
}
LABELLED |= {
    f"mix_{name}_{where}": (form.format(value), value[6:])
    for name, value in _MIX.items()
    for where, form in (
        ("token_sentence", "the token is {} ok"),
        ("api_key_sentence", "the api key was `{}`"),
        ("password_sentence", "the password for x is {} ok"),
        ("token_colon", "token: {} ok"),
        ("client_secret_json", '{{"client_secret": "{}"}}'),
    )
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
    # Labels that only a parsed value shows: a flag and its value, a name and its
    # value, a header and its value, a list or dict under a password.
    parsed = {
        "argv": ["mysql", "--password", _P2 + "a1"],
        "env": [{"name": "DB_PASSWORD", "value": _P2 + "a2"}],
        "headers": [["Authorization", "Basic " + _P2 + "a3"]],
        "passwords": [_P2 + "a4"],
        "password_of": {"db_password": {"value": _P2 + "a5"}},
        "secretKey": _P2 + "a6",
        "old_password": "stapler battery",
    }
    structured |= parsed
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
        planted |= {f"parsed_{n}": f"{_P2}a{n}" for n in range(1, 7)}
        planted["parsed_plain_words"] = "stapler battery"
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
        "\x1b[01;31m\x1b[K{}\x1b[m\x1b[K",
        "\x1b[m{}",
        "\\u0026{}",
        "\\x27{}",
        "\\f{}",
        "https://x/y?u=a%3D{}",
        "my_{}",
    ],
    ids=[
        "bare",
        "sentence",
        "written_newline",
        "colour",
        "brackets",
        "shell",
        "json",
        "grep_colour",
        "colour_reset",
        "written_unicode",
        "written_hex",
        "written_formfeed",
        "percent_code",
        "underscore",
    ],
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


def test_a_sentence_goes_on_after_a_masked_password() -> None:
    """A written newline ends the value, as a real one does."""
    text = "the password is " + "Summer" + "2026" + "\\nnext line; the end"
    masked = secret_redactor.redact_secrets(text)
    assert masked == f"the password is {MARK}\\nnext line; the end"


@pytest.mark.parametrize(
    "after",
    [
        ";User Id=sa;Database=x",
        "; User ID=sa",
        ";Initial Catalog=x",
        ";Trust Server Certificate=true;Encrypt=yes",
        ";Integrated Security=false",
    ],
)
@pytest.mark.parametrize("value", ["Pa5w" + "oRd9x", "Pa5;" + "woRd9x"])
def test_a_connection_string_keeps_its_next_setting(value: str, after: str) -> None:
    masked = secret_redactor.redact_secrets(f"Server=h;Password={value}{after}")
    assert masked == f"Server=h;Password={MARK}{after}"


@pytest.mark.parametrize(
    "after",
    [
        ";User Id=sa",
        ";Initial Catalog=x",
        ";Command Timeout=30",
        ";Application Name=x",
        ";Connection Timeout=30",
        ";Persist Security Info=true",
        ";Trust Server Certificate=true",
        ";Database=x",
        "&user=x",
    ],
)
@pytest.mark.parametrize("value", ["lamp", "violet", "lantern"])
def test_a_short_word_before_the_next_setting_is_masked(value: str, after: str) -> None:
    """Too short to count alone, but the next setting shows that it is a value."""
    masked = secret_redactor.redact_secrets("Server=h;Password=" + value + after)
    assert masked == "Server=h;Password=" + MARK + after


@pytest.mark.parametrize(
    "text",
    [
        "the secret is {};token is {} ok",
        "the secret is {};secret is {} ok",
        "the token is {};api key for bob is {} ok",
        "the secret is {})(token is {} ok",
        "the secret is {}&token is {} ok",
        "x?api_key={}&data[token]={}",
        "x?api_key={}&user[api_key]={}&b=1",
        "api_key={}&&token: {} ok",
        "x?api_key={}&headers[Authorization]=Bearer {}",
    ],
)
@pytest.mark.parametrize(
    "first", ["Kd8aPz2qWx", "Kd8a&" + "Vn6Bd3Lw8p", "KmTbxQ" + "ZaPwLqRtYv"]
)
def test_a_second_secret_right_behind_the_first_is_masked(
    text: str, first: str
) -> None:
    second = "Hs5Jf9Rm" + "3Xc7Tq"
    masked = secret_redactor.redact_secrets(text.format(first, second))
    assert second[5:] not in masked
    assert first[5:] not in masked


@pytest.mark.parametrize("name", ["pass", "pwd"])
@pytest.mark.parametrize(
    "text",
    [
        "the token is {}\\n{}={} ok",
        "token: {}&{}: {} ok",
        "token={}&&{}: {} ok",
    ],
)
def test_a_short_password_label_right_behind_a_secret_stays_a_label(
    text: str, name: str
) -> None:
    first, second = "Kd8aPz2q" + "WxVn6Bd3", "Hs5Jf9Rm" + "3Xc7Tq"
    masked = secret_redactor.redact_secrets(text.format(first, name, second))
    assert second[5:] not in masked
    assert first[5:] not in masked


def test_a_short_password_with_a_sign_inside_is_masked_whole() -> None:
    masked = secret_redactor.redact_secrets("password=" + "lamp&Zq user=sa")
    assert masked == f"password={MARK} user=sa"


@pytest.mark.parametrize("label", ["secret", "api_key", "client_token"])
def test_a_short_secret_before_the_next_setting_is_masked(label: str) -> None:
    masked = secret_redactor.redact_secrets(f"Server=h;{label}=" + "violet;User Id=sa")
    assert masked == f"Server=h;{label}={MARK};User Id=sa"


@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("x?secret={}&page=2", _LATE),
        ("x?api_key={}&user=sa&b=1", _LATE),
        ("(the secret is {}).", _LATE),
        ("the token is {}; then go on", _LATE),
    ],
)
def test_what_follows_a_masked_value_stays(text: str, value: str) -> None:
    assert secret_redactor.redact_secrets(text.format(value)) == text.format(MARK)


@pytest.mark.parametrize("label", ["password=", "**Password:** ", "`token`: `"])
def test_a_masked_value_is_not_masked_again(label: str) -> None:
    """The stars of the mark are not the stars of a bold label."""
    once = secret_redactor.redact_secrets(label + _K)
    assert once == label + MARK
    assert secret_redactor.redact_secrets(once) == once


_MIXED_16 = "KmTbxQz" + "ZaPwLqRtYv"[:9]


@pytest.mark.parametrize("field", ["client_secret", "api_key", "token"])
@pytest.mark.parametrize(
    "value",
    [
        *_MIX.values(),
        *(
            _MIXED_16[:at] + sign + _MIXED_16[at + 1 :]
            for sign in ",;|<)&>}`"
            for at in range(3, 8)
        ),
        "Kd8,a" + "Pz2qW",
        "Kd8a(" + "Pz2qW",
        # The second half alone is masked in any text.
        "Kd8aPz2q&" + "token=" + "Vn6Bd3Lw8pHs5J",
        "KmTbxQZaPwLqRtYv" + "\n",
    ],
)
def test_a_random_value_in_a_secret_field_is_masked_whole(
    field: str, value: str
) -> None:
    """The field is the label, and the value ends where the string ends."""
    assert secret_redactor.mask_secret_values({field: value}) == {field: MARK}
    text = json.dumps({"tool": {field: value}})
    masked = json.loads(secret_redactor.mask_secret_values(text))
    assert masked == {"tool": {field: MARK}}


@pytest.mark.parametrize(
    "value",
    [
        "ApiKeyProvider",
        "RegCreateKeyEx",
        "getHTTPToken",
        "Optional[SecretStr]",
        "step2,step3;step4",
        "KAFKA_SASL_USER2",
        "config/Auth/TokenStore.tsx",
        "settings.get(name2)",
        "<token-from-step2>",
        "$GH_TOKEN2",
        "2026-12-31T18:07Z",
        '{"count":12,"ok":true}',
        "user2@example.com",
        "1234" + "5678",
    ],
)
@pytest.mark.parametrize("field", ["auth", "token", "client_secret"])
def test_a_name_in_a_secret_field_stays(field: str, value: str) -> None:
    assert secret_redactor.mask_secret_values({field: value}) == {field: value}


def test_a_random_looking_value_in_any_other_field_stays() -> None:
    ordinary = {
        "max_tokens": "Kd8aPz2qWx",
        "token_count": 12345678,
        "secret_file": "/srv/Kd8a/Pz2q",
        "api_key_id": "Kd8aPz2qWx",
        "token": True,
        "commit": "2127ff44627053d14b9266680a33c244fa62ad0e",
        "path": "src/3f9ab2c17d/Kd8aPz2q.py",
        "branch": _MIX["letters"],
    }
    assert secret_redactor.mask_secret_values(ordinary) == ordinary


@pytest.mark.parametrize("tail", ["pass", "pwd", "auth", "token"])
@pytest.mark.parametrize(
    "form",
    [
        "the password is {} ok",
        "the secret is {} ok",
        "the api key is {} ok",
        "the token is {} ok, the rest is here",
        "token={} ok",
        "token: {} ok",
        "client_secret: {} ok",
        "secret={} ok",
    ],
)
@pytest.mark.parametrize("first", ["Kd8aPz2q" + "WxVn", "KmTb7Q" + "ZaPwLq"])
def test_a_secret_that_holds_a_label_word_is_masked_whole(
    first: str, form: str, tail: str
) -> None:
    """Only a separator or "is" behind the word makes it the next label."""
    signs = "&;" if " is " in form else "&"
    for sign in signs:
        masked = secret_redactor.redact_secrets(
            form.format(first + sign + tail + "Hs5Jf9")
        )
        assert masked == form.format(MARK), sign


@pytest.mark.parametrize("label", ["secret=", "token=", "api_key=", "token: "])
@pytest.mark.parametrize("sign", ",;|<>)}]")
def test_a_sign_inside_a_random_mix_behind_a_label_does_not_end_it(
    label: str, sign: str
) -> None:
    value = "KmTTbQ" + "QZaPPw" + sign + "RtYvHs5Jf9"
    assert secret_redactor.redact_secrets(f"{label}{value} ok") == f"{label}{MARK} ok"


@pytest.mark.parametrize("after", [",name=x", ";User Id=sa", "|host:x", ") ok", "; ok"])
def test_what_follows_a_random_mix_stays(after: str) -> None:
    masked = secret_redactor.redact_secrets("token=" + _MIX["letters"] + after)
    assert masked == f"token={MARK}{after}"


@pytest.mark.parametrize("label", ["api key", "token", "credential"])
@pytest.mark.parametrize("sign", "&;)")
@pytest.mark.parametrize("value", ["kQRtv9{}token" + "AB9", "QKtRWs{}pass" + "wK9"])
def test_a_sign_between_two_random_parts_does_not_end_the_value(
    label: str, sign: str, value: str
) -> None:
    masked = secret_redactor.redact_secrets(f"the {label} is {value.format(sign)} ok")
    assert masked == f"the {label} is {MARK} ok"


@pytest.mark.parametrize("label", ["credential", "secret", "token", "password"])
@pytest.mark.parametrize(
    "path",
    [
        "src/3f9ab2c17d4e/Kd8a/b.py",
        "/srv/work2/3f9ab2c17d4e/state",
        "./3f9ab2c17d4e/Kd8a/x1",
        "~/3f9ab2c17d4e/Kd8a/x1",
        "/opt/x/3f9ab2c17d4e/a1b2",
        "a1/3f9ab2c17d4e/Kd8a.yaml",
    ],
)
def test_a_path_in_a_sentence_stays(label: str, path: str) -> None:
    text = f"the {label} path is {path} and it stays"
    assert secret_redactor.redact_secrets(text) == text


@pytest.mark.parametrize("sign", "?~:{|,<")
@pytest.mark.parametrize("label", ["secret", "token", "password", "api key"])
def test_a_sign_inside_a_random_mix_does_not_end_it(label: str, sign: str) -> None:
    value = "KmTb7Q" + "ZaPwLq" + sign + "RtYvHs5Jf9"
    masked = secret_redactor.redact_secrets(f"the {label} is {value} ok")
    assert masked == f"the {label} is {MARK} ok"


def test_two_names_that_are_equal_after_masking_keep_both_values() -> None:
    names = [KEYS["linear"], KEYS["linear"][:-1] + "z"]
    masked = secret_redactor.mask_secret_values({names[0]: 1, names[1]: 2})
    assert list(masked.values()) == [1, 2]
    assert not any(name in masked for name in names)


def test_a_field_named_in_two_words_is_masked() -> None:
    masked = secret_redactor.mask_secret_values({"API key": _K, "Client Secret": _K})
    assert list(masked.values()) == [MARK, MARK]


_LOWER = "violet" + "harborlantern"
#: Values of plain words or digits that their exact label makes a secret.
_BLOCKED = {
    "client_secret_yaml": f"client_secret: {_LOWER}",
    "client_secret_json": f'{{"clientSecret":"{_LOWER}"}}',
    "secret_sentence": "the secret is " + "violet-" + "harbor-42",
    "secret_exclamation": "secret: " + "viol!" + "etHarbor",
    "secret_dotted": "secret: " + "violet." + "harbor.lantern1",
    "secret_snake": "secret=" + "violet_" + "harbor_lantern",
    "token_digits": "token: " + "83749" + "26150",
}


@pytest.mark.parametrize("name", sorted(_BLOCKED))
def test_the_leak_guard_blocks_plain_words_behind_an_exact_label(name: str) -> None:
    event = {"hook_event_name": "SubagentStop"}
    event["last_assistant_message"] = "Report. " + _BLOCKED[name]
    result = subagent_secret_leak_guard.scan_stop_event(event)
    assert result.verdict == "block"


def test_the_leak_guard_names_the_rule_that_matched() -> None:
    """The names stand in the order of the patterns."""
    signed = "xQ7bK(m2Tz9wRf4Lp8Hd"
    said = {"password": _P2[:3] + "9xQ", "credential": _P2, "token": signed}
    found = {
        label: subagent_secret_leak_guard.scan_stop_event(
            {"last_assistant_message": f"the {label} is {value}"}
        ).locations
        for label, value in said.items()
    }
    assert found == {
        "password": ("pattern=password-sentence line=1",),
        "credential": ("pattern=prose-mix line=1", "pattern=prose-credential line=1"),
        "token": ("pattern=signed-sentence line=1",),
    }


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


def _append(jdir: Path, correlation_id: str | None, turn_id: str | None) -> str | None:
    return appender.append_event(
        event_type="prompt.submitted",
        payload={"note": CONTROL},
        correlation_id=correlation_id,
        cwd=None,
        actor=None,
        host_turn_id=turn_id,
        agent_id=None,
        transcript_path=None,
        session_id=SESSION,
        journal_dir=str(jdir),
    )


def test_a_key_in_the_ids_of_an_event_is_masked(jdir: Path) -> None:
    turn = _append(jdir, f"run {KEYS['linear']}", f"turn {KEYS['github_ghs']}")
    (entry,) = journal.list_pending(jdir)
    assert entry.record.correlation_id == f"run lin_{MARK}"
    assert entry.record.payload["turn_id"] == turn == f"turn ghs_{MARK}"
    found = _text(jdir.parent)
    assert CONTROL in found
    assert KEYS["linear"] not in found
    assert KEYS["github_ghs"] not in found


@pytest.mark.parametrize(
    "ordinary",
    [SESSION, "unknown", "run-28817263512", "9f86d081" * 5, f"{SESSION}:turn-3", None],
)
def test_the_ordinary_ids_of_an_event_stay(ordinary: str | None, jdir: Path) -> None:
    turn = _append(jdir, ordinary, ordinary)
    # Without an id of the host the appender counts the turns of the session itself.
    expected = ordinary or f"{SESSION}:turn-1"
    (entry,) = journal.list_pending(jdir)
    assert entry.record.correlation_id == ordinary
    assert entry.record.payload["turn_id"] == turn == expected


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


def test_a_key_at_the_cut_of_an_agent_name_leaves_no_piece(tmp_path: Path) -> None:
    transcript = tmp_path / "agent-a1.jsonl"
    name = "m" * (hook_lane_attribution._LANE_NAME_CHARS - 21) + " " + KEYS["linear"]
    transcript.with_name("agent-a1.meta.json").write_text(json.dumps({"name": name}))
    lane = hook_lane_attribution.sidecar_lane_name(str(transcript), SESSION, "a1")
    assert lane.startswith("m" * 90), "control: the sidecar was read"
    assert KEYS["linear"][:12] not in lane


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
    [
        "\n",
        "\r\n",
        "\\n",
        "\\\\n",
        "\n    ",
        '\\n"\n"',
        "\n+",
        "\n   12\t",
        "\n-",
        "\n# ",
        "\nkeys/k.pem:12:",
        "\nkeys/my-k.pem-12-",
        "\n    12\u2192",
    ],
    ids=[
        "real",
        "crlf",
        "written",
        "written_twice",
        "indented",
        "strings",
        "diff",
        "numbered",
        "diff_removed",
        "comment",
        "search",
        "search_context",
        "arrow",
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


def _patch(prefix: str) -> dict[str, Any]:
    lines = [prefix + line for line in _pem("\n").split("\n")]
    after = [prefix + "", prefix + "the end"]
    counts = {"oldStart": 1, "oldLines": 0, "newStart": 1, "newLines": len(lines)}
    return counts | {"lines": [" " + CONTROL, *lines, *after]}


def _file_result(tool: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """The input and the result of an Edit and of a Write, as Claude Code sends them."""
    where = "/work/keys/server.pem"
    if tool == "Edit":
        # The key was there before: it stands in the patch and in originalFile.
        original = f"{CONTROL}\n{_pem(chr(10))}\n\nthe end\n"
        change = {"file_path": where, "old_string": "x", "new_string": "y"}
        return change, {
            "filePath": where,
            "oldString": "x",
            "newString": "y",
            "originalFile": original,
            "structuredPatch": [_patch(" ")],
            "userModified": False,
            "replaceAll": False,
        }
    content = f"{CONTROL}\n{_pem(chr(10))}\n\nthe end\n"
    return {"file_path": where, "content": content}, {
        "type": "update",
        "filePath": where,
        "content": content,
        "structuredPatch": [_patch("+")],
        "originalFile": "x\n",
    }


@pytest.mark.parametrize("tool", ["Edit", "Write"])
def test_a_private_key_in_the_lines_of_a_file_result_never_reaches_a_queue(
    tool: str, jdir: Path
) -> None:
    """``structuredPatch`` holds one string for each line: no string holds a whole key."""
    tool_input, response = _file_result(tool)
    hook = _stdin("tool_result", "", {}) | {"tool_name": tool}
    hook |= {"tool_input": tool_input, "tool_response": response}
    for script in _SURFACES["tool_result"][0]:
        _run_script(script, hook, jdir)
    _wait_for(jdir, 1, 2)
    for place in (jdir, journal.cloud_spool_dir(jdir), jdir.parent):
        found = _text(place)
        assert CONTROL in found, f"control: nothing was searched in {place}"
        assert "the end" in found
        assert [line for line in _pem_body() if line in found] == [], place.name


@pytest.mark.parametrize("prefix", [" ", "+", "-", ""])
@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
def test_a_list_keeps_its_length_and_its_other_lines(prefix: str, footer: bool) -> None:
    key = [prefix + line for line in _pem("\n", footer=footer).split("\n")]
    before, after = [" first", 7, None], [prefix, prefix + "plain words", {"a": "b"}]
    masked = secret_redactor.mask_secret_values([*before, *key, *after])
    assert len(masked) == len(before) + len(key) + len(after)
    assert masked[:3] == before
    assert masked[-3:] == after
    assert masked[3:-3] == [
        prefix + MARK,
        *[MARK] * (len(key) - 1),
    ]
    assert [line for line in _pem_body() if line in json.dumps(masked)] == []


#: How one line of a file stands in an item of a list: ``(number, line) -> item``.
_ITEMS: dict[str, Callable[[int, str], Any]] = {
    "objects": lambda n, line: {"n": n, "line": line},
    "objects_with_more_text": lambda n, line: {"type": "add", "line": line, "by": "me"},
    "pairs": lambda n, line: [n, line],
    "pairs_of_strings": lambda n, line: [f"L{n}", line],
    "objects_in_objects": lambda n, line: {"node": {"n": n, "text": {"raw": line}}},
    "lists_in_objects": lambda n, line: {"content": [{"type": "text", "text": line}]},
}


@pytest.mark.parametrize("form", sorted(_ITEMS))
@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
def test_a_private_key_with_a_line_in_each_item_of_a_list_is_masked(
    form: str, footer: bool
) -> None:
    key = _pem("\n", footer=footer).split("\n")
    lines = [CONTROL, *key, "", "the end"]
    left = [CONTROL, *[MARK] * len(key), "", "the end"]
    rows = {"rows": [_ITEMS[form](n, line) for n, line in enumerate(lines)]}
    masked = {"rows": [_ITEMS[form](n, line) for n, line in enumerate(left)]}
    assert secret_redactor.mask_secret_values(rows) == masked
    written = secret_redactor.mask_secret_values({"text": json.dumps(rows)})
    assert json.loads(written["text"]) == masked


@pytest.mark.parametrize(
    "line",
    [
        *(" {}", "+{}", "-{}", "# {}", "> {}", "  - {}", "{}\r", "{} "),
        *(
            '"{}\\\\n"',
            "'{}',",
            "12:{}",
            "12-{}",
            "k/x.pem:12:{}",
            "k/my-x.pem-12-{}",
            "  12\t{}",
            "12\u2192{}",
            " " * 17 + "{}",
            "12:" + " " * 9 + "{}",
        ),
    ],
)
@pytest.mark.parametrize(
    "extra", ["", "Proc-Type: 4,x", "DEK-Info: x,1", "Version: x y", "Comment: x"]
)
@pytest.mark.parametrize("block", ["", " BLOCK"])
@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
def test_what_stands_around_a_line_of_a_private_key_does_not_hide_it(
    footer: bool, block: str, extra: str, line: str
) -> None:
    kind = "PRIVATE" + f" KEY{block}-----"
    head = [f"-----BEGIN {kind}", *([extra, ""] if extra else []), *_pem_body()]
    key = head + [f"-----END {kind}"] * footer
    rows = [{"line": line.replace("{}", part)} for part in [CONTROL, *key, CONTROL]]
    masked = [row["line"] for row in secret_redactor.mask_secret_values(rows)]
    assert all(MARK in text for text in masked[1:-1] if text.strip(" +-#>\r"))
    assert [part for part in _pem_body() if part in "".join(masked)] == []
    assert masked[0] == rows[0]["line"] and masked[-1] == rows[-1]["line"]


@pytest.mark.parametrize("size", [16, 30, 39])
def test_a_private_key_of_short_lines_in_objects_is_masked(size: int) -> None:
    head, *body, foot = _pem("\n").split("\n")
    text = "".join(body)
    parts = [text[at : at + size] for at in range(0, len(text), size)]
    rows = [{"line": part} for part in (head, *parts, foot)]
    masked = secret_redactor.mask_secret_values(rows)
    assert masked == [{"line": MARK}] * len(rows)


@pytest.mark.parametrize("form", ["objects", "pairs", "lists_in_objects"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
@pytest.mark.parametrize("together", [1, 2], ids=["one_line", "two_lines"])
@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
def test_lines_that_end_or_begin_with_a_newline_are_masked_as_in_plain_strings(
    footer: bool, together: int, newline: str, form: str
) -> None:
    key = _pem("\n", footer=footer).split("\n")
    parts = [key[at : at + together] for at in range(0, len(key), together)]
    for texts in (
        [newline.join(part) + newline for part in parts],
        [newline + newline.join(part) for part in parts],
        [newline.join(part) for part in parts],
    ):
        plain = secret_redactor.mask_secret_values([CONTROL, *texts, "the end"])
        assert plain[0] == CONTROL and plain[-1] == "the end"
        assert all(MARK in text for text in plain[1:-1])
        rows = [_ITEMS[form](0, text) for text in [CONTROL, *texts, "the end"]]
        masked = secret_redactor.mask_secret_values(rows)
        expected = [_ITEMS[form](0, text) for text in plain]
        # The carriage return behind the last line may go with that line.
        written = [json.dumps(v).replace("\\r", "") for v in (masked, expected)]
        assert written[0] == written[1]


_HASH = hashlib.sha256(b"a file").hexdigest()
_PICTURE = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" * 2


@pytest.mark.parametrize(
    "first",
    [
        *(_HASH, _HASH[:40], _HASH.upper()),
        *(f"{start}{_PICTURE}" for start in ("iVBORw0KGgo", "/9j/", "R0lGOD", "UklGR")),
    ],
    ids=["sha256", "sha1", "capitals", "png", "jpeg", "gif", "webp"],
)
def test_hashes_and_pictures_below_a_key_header_stay(first: str) -> None:
    header = "-----BEGIN PRIVATE" + " KEY-----"
    rows = [{"line": line} for line in [header, first, _PICTURE, "the end"]]
    alone = {"line": secret_redactor.redact_secrets(header)}
    assert secret_redactor.mask_secret_values(rows) == [alone, *rows[1:]]


@pytest.mark.parametrize("end", ["-12-", ":12:", "-2027-01-02", ".bak-3-"])
@pytest.mark.parametrize("number", ["1-", "12:"])
def test_a_numbered_key_line_with_a_number_at_its_end_is_masked(
    number: str, end: str
) -> None:
    key = _pem("\n", footer=False).split("\n")[:4]
    text = "\n".join([key[0], *(f"{number}{line}{end}" for line in key[1:])])
    masked = secret_redactor.redact_secrets(text)
    assert [line for line in key[1:2] if line in masked] == []


def test_a_line_like_a_hash_in_a_whole_private_key_is_masked() -> None:
    header, *body = _pem("\n").split("\n")
    rows = [{"line": line} for line in [header, _HASH, *body]]
    assert secret_redactor.mask_secret_values(rows) == [{"line": MARK}] * len(rows)


@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
@pytest.mark.parametrize("between", ["", "\n", "--\n", "+"])
@pytest.mark.parametrize("kind", ["RSA ", "", "OPENSSH ", "EC ", "ENCRYPTED "])
@pytest.mark.parametrize("listed", [False, True], ids=["one_text", "list"])
def test_a_private_key_right_after_a_cut_off_one_is_masked(
    listed: bool, kind: str, between: str, footer: bool
) -> None:
    first = "\n".join(_pem("\n").split("\n")[:3])
    second = _pem("\n", kind=kind, footer=footer)
    text = f"{first}\n{between}{second}\nthe end"
    value: Any = text.split("\n") if listed else text
    written = json.dumps(secret_redactor.mask_secret_values(value))
    left = [n for n, line in enumerate(second.split("\n")) if line in written]
    assert left == [] and "the end" in written


def test_a_private_key_in_pairs_deep_in_other_lists_is_masked() -> None:
    rows: Any = [[n, line] for n, line in enumerate(_pem("\n").split("\n"))]
    left: Any = [[n, MARK] for n in range(len(rows))]
    for _ in range(30):
        rows, left = [rows, "x"], [left, "x"]
    assert secret_redactor.mask_secret_values(rows) == left


def test_a_list_that_stands_in_two_places_is_masked_in_each_by_itself() -> None:
    rows = ["12345678", *_pem("\n", footer=False).split("\n")[:3]]
    value = {"a": rows, "b": [rows, "x"]}
    left = ["12345678", *[MARK] * 3]
    assert secret_redactor.mask_secret_values(value) == {"a": left, "b": [left, "x"]}


@pytest.mark.parametrize("after", ["the end", "thanks", "OMN-19551", "", "12345678"])
@pytest.mark.parametrize("footer", [True, False], ids=["whole", "cut_off"])
def test_a_private_key_within_one_text_leaves_the_next_text(
    footer: bool, after: str
) -> None:
    whole = _pem("\n")
    key = whole if footer else whole[: whole.index(_pem_body()[-1]) - 1]
    alone = secret_redactor.redact_secrets(key)
    rows = [{"text": text} for text in (key, after, key, key, after)]
    masked = secret_redactor.mask_secret_values(rows)
    assert [row["text"] for row in masked] == [alone, after, alone, alone, after]


@pytest.mark.parametrize("last", [[], ["Kd8a" + "Pz2qWx"], ["Kd8="]])
@pytest.mark.parametrize("lines", [1, 24])
def test_a_cut_off_private_key_in_objects_is_masked_to_the_end(
    lines: int, last: list[str]
) -> None:
    head = "-----BEGIN PRIVATE" + " KEY-----"
    rows = [{"line": part} for part in [head, *_pem_body()[:lines], *last]]
    masked = secret_redactor.mask_secret_values(rows)
    assert masked == [{"line": MARK}] * len(rows)


def test_a_private_key_in_tuples_is_masked() -> None:
    rows = tuple(enumerate(_pem("\n").split("\n")))
    masked = secret_redactor.mask_secret_values(rows)
    assert masked == [[n, MARK] for n in range(len(rows))]


def test_a_list_within_a_list_is_masked_for_its_own_key_too() -> None:
    """The third items are the start and a line of two keys, and each list holds one."""
    key = _pem("\n", footer=False).split("\n")
    masked = secret_redactor.mask_secret_values([["a", "a", *key], ["a", *key]])
    assert masked == [["a", "a", *[MARK] * len(key)], ["a", *[MARK] * len(key)]]


def test_a_string_that_ends_one_key_and_starts_the_next_is_masked_twice() -> None:
    lines = _pem("\n").split("\n")
    half = len(lines) // 2
    between = "\n".join([*lines[half:], "between", *lines[:half]])
    given = ["\n".join(lines[:half]), between, "\n".join(lines[half:])]
    masked = secret_redactor.mask_secret_values(given)
    assert masked == [MARK, f"{MARK}\nbetween\n{MARK}", MARK]


def test_key_headers_in_the_texts_of_a_list_do_not_join_them() -> None:
    """Only a key that runs over several items makes them one text."""
    header = "-----BEGIN PRIVATE" + " KEY-----"
    texts = [
        f"A key file starts with {header} and",
        "then its lines.",
        f"See {header}.",
    ]
    masked = secret_redactor.mask_secret_values([{"text": text} for text in texts])
    alone = [secret_redactor.redact_secrets(text) for text in texts]
    assert masked == [{"text": text} for text in alone]
    assert "and" in alone[0] and alone[1] == texts[1]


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


#: Code and prose behind a token, auth or credential label: none of it is a key.
_ORDINARY |= {
    "code_count": "self._token_count = context_size_bytes\nn = usage.token_total",
    "code_budget": "max_token_budget: int = DEFAULT_TOKEN_BUDGET",
    "code_type": "access_token: str\n_token_verifier: TokenVerifier | None = None",
    "code_name": "_credential_source = credential_source\nauth = oauth2_session",
    "code_argument": "f(token=token, api_key=api_key, password=password)\n",
    "code_client": "_secret_client: SecretClient\ndb_password: SecretStr",
    "token_file": "export ONEX_TOKEN_FILE=/srv/u/.config/onex/token1",
    "token_path": "token: src/a1/b.py, secret_file=/run/secrets/db-1/token",
    "secret_name": "secret_name=omninode-dev-runtime2 token_type: bearer_token_v2",
    "page_token": '{"nextPageToken": "CAUQAA2x9Zq7Xw4Kp9", "page_token": "2"}',
    "cancellation": f"cancellation_token={SESSION}",
    "budget_prose": "the token budget is 5000, then the token limit is 1_000_000_000",
    "ticket": "token: OMN-19551, credential: omninode-dev-2, auth: oauth2-login",
    "authorization": '{"authorization": "operator said yes at 18:07"}',
    "authorization_text": "authorization: required, or authorization: 2026-12-31T18:07Z",
    "shell_pwd": "PWD=/srv/u/work2/x\nOLDPWD=/srv/u/Work3/y",
    "url_port": "http://localhost:3000/a@b, https://h:8443?m=a@b, git@github.com:Omni/x.git",
    "url_list": '["http://localhost:3000","a@b.c","http://h:80\',\'x@y"]',
    "dashes": "- a\n- b\n# c\nfile:12: d\n--password-stdin and --token-file /a/b1",
}

#: Signs between ordinary words behind a label.
_ORDINARY["signs"] = (
    "the token is OMN-19551;OMN-28236 and the api key is v1.2;v1.3\n"
    "the token is step2;step3, the token is lookup(a1;b2c3d4)\n"
    "password=test and password=form\n"
)

#: Names in code and paths hold capitals too, but no random mix.
_ORDINARY["camel_names"] = (
    "the token is OmniNodeTokenRotationModel, the api key is ApiKeyCredentialProvider\n"
    "the token is AwsKeyStore; auth = ***REDACTED*** token: /Opt/Ab/Cd/README\n"
)

#: The labels of chat, markdown and code with no key behind them.
_ORDINARY |= {
    "sentence": "the password is required! The password is SecretStr, the password is "
    "OMN-19551; the password is in step2. The token is omninode-dev-2 (the secret is not).",
    "bold": "**Token:** OMN-19551\n**Secret:** `omninode-dev-2`\n**Password:** required\n"
    "**API key**: `settings.api_key`\n*Token:* none, 2**token",
    "two_words": "api key: see docs/keys-2.md, secret key: none, API key: required",
    "annotated": 'password: str = ""\ntoken: str = settings.token\napi_key: str = API_KEY',
    "brackets": 'os.environ["API_KEY"] = value\nrow["token"] = row_token\nx[token] = y',
    "formatted": "f'bad token: {value!r} and secrets_dir={self.secrets_dir!r}'",
    "setenv": 'monkeypatch.setenv("X_TOKEN", "test-token")\nsetenv("API_KEY", value)',
    "other_keys": "CACHE_KEY="
    + "9f86d081" * 4
    + "\nSORT_KEY=createdAt2 key: abc123def4",
    "secret_names": "secret = webhook_signing_secret\nf(secret=my_client_secret)",
    "token_numbers": "token: 5000, max_token: 10000000, token_total=12345678",
    "client_secret_words": "client_secret: required\nclientSecret: string\n"
    "client_secret: SecretStr\nclient_secret: client_secret_value",
}


@pytest.mark.parametrize(
    "value",
    [
        {"authorization": "operator said yes at 18:07"},
        {"authorization": "required"},
        {"token": "OMN-19551"},
        {"auth": "oauth2-login"},
        {"secret": "secret_redactor.py"},
        {"cancellation_token": SESSION},
        {"nextPageToken": "CAUQAA2x9Zq7Xw4Kp9"},
        {"argv": ["--token-file", "/srv/u/.config/onex/token1", "--password"]},
        {"required": ["password", "username1"]},
        {"password": {"type": "string", "description": "The password of step 2"}},
        {"name": "retries", "value": "Tr0ub4dor"},
    ],
    ids=lambda v: next(iter(v)),
)
def test_a_field_that_holds_no_key_is_left_alone(value: dict[str, Any]) -> None:
    assert secret_redactor.mask_secret_values(value) == value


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
    (event,) = [dict(r.payload) for r in records if r.event_type == "hook.event"]
    ref = _only_reference(event)
    canonical = json.dumps(
        tool_input, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    assert ref["value"].encode() == canonical.encode()
    assert ref["length"] == len(canonical)


def _only_reference(event: dict[str, Any]) -> dict[str, Any]:
    (ref,) = event["content_refs"]
    return dict(ref)


def test_the_reference_length_is_the_length_of_the_masked_value(jdir: Path) -> None:
    hook = {
        "session_id": SESSION,
        "hook_event_name": "UserPromptSubmit",
        "prompt": f"use {KEYS['anthropic']} now",
    }
    assert claude_mod.capture(hook, journal_dir=jdir) == 1
    (entry,) = journal.list_pending(jdir)
    ref = _only_reference(dict(entry.record.payload))
    assert ref["value"] == f"use sk-{MARK} now"
    assert ref["length"] == len(ref["value"])


# ---------------------------------------------------------------------------
# AC6e -- the mask itself fails
# ---------------------------------------------------------------------------

_BROKEN = """

class _Broken:
    def subn(self, _replacement, text):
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


@pytest.mark.parametrize("field", ["client_secret", "api_key", "token"])
@pytest.mark.parametrize("name", ["value", "data", "raw", "current"])
def test_a_key_under_a_plain_name_in_a_secret_field_is_masked(
    field: str, name: str
) -> None:
    key = "q7" + "Xk2m" + "P9vL" + "t4Rz"
    held = {field: {name: key, "deeper": {name: [key]}}}
    for given in (held, {"text": json.dumps(held)}):
        assert key not in json.dumps(secret_redactor.mask_secret_values(given))


def test_what_describes_a_secret_field_stays_readable() -> None:
    held = {
        "token": {
            "id": "7f3a91c2-5b6e-4d1f-9a07-2c8e4b6d1f30",
            "name": "deploy-bot-2",
            "fullname": "google.auth.jwt.PyJWKClient2",
            "path": "/srv/keys/9a06e4fec9d07cf3/token.txt",
            "sha256": "9a06e4fec9d07cf334c306f79bb25084",
            "expires_at": "2027-01-01T10:00:00Z",
            "count": 12,
            "type": "bearer",
        },
        "secret": {"name": "db-login", "key": "db-url", "optional": False},
    }
    assert secret_redactor.mask_secret_values(held) == held


@pytest.mark.parametrize(
    "sign", [",", ";", "<", ">", "|", "(", ")", "[", "]", "{", "}"]
)
@pytest.mark.parametrize(
    "label",
    [
        "token: ",
        "secret=",
        'api_key = "',
        "password=",
        "password: ",
        "the password is ",
        "the token is ",
    ],
)
@pytest.mark.parametrize("at", [2, 5, 11])
def test_a_random_value_with_a_sign_inside_is_not_left_whole(
    label: str, sign: str, at: int
) -> None:
    value = "xQ7" + "bKm2" + "Tz9" + "wRf4" + "Lp8" + "Hd"
    value = value[:at] + sign + value[at:]
    for mask in (secret_redactor.redact_secrets, schemas.sanitize_text):
        assert value not in mask(f"use {label}{value}\n")


@pytest.mark.parametrize(
    "line",
    [
        "token = base64.urlsafe_b64decode(token.issuer_public_key)",
        "private_key = Ed25519PrivateKey.from_private_bytes(d)",
        "private_key = ec.generate_private_key(ec.SECP256R1())",
        "credentials = base64.b64encode(",
        "private_key = ed25519.Ed25519PrivateKey.generate()",
        "private_key = x25519.X25519PrivateKey.from_private_bytes(raw)",
        "api_key: **missing/expired**, see the log",
        "Secrets: **none-detected**; done",
        "pass: **NOT_APPLICABLE_HERE**, no finding",
        "api_key: " + "X" * 24 + "_replace_me",
        "secret = os.environ[DB_SETTING_2]",
        "token: step2,step3,step4",
    ],
)
def test_a_call_named_with_words_stays_readable(line: str) -> None:
    assert secret_redactor.redact_secrets(line) == line


@pytest.mark.parametrize("label", ["token: ", "secret=", "password=", "the token is "])
def test_a_value_that_starts_like_a_word_is_not_taken_for_a_call(label: str) -> None:
    value = "look" + "(" + "m2Tz9" + "wRf4" + "Lp8" + "Hd"
    assert value not in secret_redactor.redact_secrets(f"use {label}{value}\n")


@pytest.mark.parametrize("label", ["token: ", "secret: ", "api_key: ", "password: "])
@pytest.mark.parametrize(
    "value", ["x9[K;m2(b)<w|f}4", "h{d],n7(e>R|s)k3", "p4V(b)[z;1,C}h|q"]
)
def test_a_value_full_of_signs_is_not_left_whole(label: str, value: str) -> None:
    assert value not in secret_redactor.redact_secrets(f"use {label}{value}\n")


@pytest.mark.parametrize("field", ["token", "api_key", "client_secret"])
@pytest.mark.parametrize(
    "value", ["x9[K;m2(b)<w|f}4", "h{d],n7(e>R|s)k3", "k7[a;B2,c|d<E5]"]
)
def test_a_parsed_value_full_of_signs_is_masked(field: str, value: str) -> None:
    masked = secret_redactor.mask_secret_values({field: value})
    assert masked == {field: "***REDACTED***"}


def test_few_random_parsed_values_stay_whole() -> None:
    signs = "".join(c for c in string.punctuation if c not in "'\"`\\")
    chars = string.ascii_letters + string.digits + signs
    pick = random.Random(7)
    values = ["".join(pick.choices(chars, k=16)) for _ in range(1000)]
    whole = [
        v
        for v in values
        if secret_redactor.mask_secret_values({"api_key": v}) == {"api_key": v}
    ]
    assert len(whole) <= 40


@pytest.mark.parametrize(
    "value",
    [
        "get_token(a,b=1)[0]",
        "dict[str,list[int]]",
        "Callable[[str,int],bool]",
        "os.environ[DB_KEY]",
        "a=1&b=2&c=3",
        "step2,step3,step4",
    ],
)
def test_a_parsed_call_type_or_list_stays_readable(value: str) -> None:
    assert secret_redactor.mask_secret_values({"token": value}) == {"token": value}


@pytest.mark.parametrize(
    ("separator", "value"),
    [
        (":=", ";NSZqy:rPHGLG0]y"),
        (":=", "$(&>cl@EIKo@-NP("),
        (":=", "*BQ_s>Hx#OIfsdpn"),
        (":*", ")nejyRvpl-?z)8;["),
        (":*", "=mNN]Iaqn>:.DGA/"),
        (":*", "OHsrk[<$-b/wuikw"),
    ],
)
def test_a_sign_of_a_tight_separator_still_counts(separator: str, value: str) -> None:
    for mask in (secret_redactor.redact_secrets, schemas.sanitize_text):
        assert value not in mask(f"token{separator}{value}\n")
