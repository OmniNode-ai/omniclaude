# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The mask of hook events stays inside the hook's time (OMN-19551 AC6g).

The failure these tests catch: a long text makes the mask run past the hook's time budget,
because a pattern costs the square of the text. They stand apart from
test_hook_secret_mask_omn19551.py because the patterns before the change do not finish
them, so that file could not be run on the merge base.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from tests.unit.hooks import test_hook_secret_mask_omn19551 as mask

pytestmark = pytest.mark.unit

# The module above has put the hook library on the path.
import hook_emit_bounded as bounded  # noqa: E402

#: The queue of a test's own, and the machine's settings switched off.
jdir = mask.jdir
_capture_on = mask._capture_on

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
        "keys": fill(mask.KEYS["anthropic"] + " "),
        "header_then_prose": header + fill("\nplain words follow here"),
        "header_then_base64": header + fill("QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo"),
        "headers": fill(header + " "),
        "brackets": "[" * _MB,
        # Each cost the square of its length in the first version.
        "backslashes_after_a_label": "password=" + "\\" * _MB,
        "backslashes": "\\" * _MB,
        "labels_with_equals": fill("passphrase="),
        "labels_with_colon": fill("passphrase:"),
        "labels_after_a_slash": fill("a/passphrase="),
        "name_of_labels": fill("a_token_secret_password_"),
        "curl": fill("curl "),
        "quoted_labels": fill("password='x "),
        "key_starts_mixed": fill("eyJ-AQ.gsk_-SG."),
        # Each written newline starts a label whose value is the next such label.
        "labels_after_written_newlines": fill("\\nauth:"),
        "sentence_of_next_labels": "the secret is KmTb7QZaPwLq" + fill("&token Kd8a;"),
        "sentence_of_brackets": "the token is KmTb7QZaPwLq?" + "[" * _MB,
        "sentence_of_folders": fill("the secret is /Kd8/aPz/KmTb7QZaPwLq/a "),
    }


@pytest.mark.parametrize("name", sorted(_long_texts()))
def test_one_megabyte_is_masked_well_inside_the_hook_budget(name: str) -> None:
    text = _long_texts()[name]
    start = time.process_time()
    mask.secret_redactor.mask_secret_values({"tool_response": {"stdout": text}})
    spent = time.process_time() - start
    print(f"AC6g {name}: {spent:.2f}s")
    # One capture masks a text at most a few times.
    assert spent < 5


@pytest.mark.parametrize("name", sorted(_long_texts()))
def test_a_long_tool_output_is_masked_while_the_user_waits(name: str) -> None:
    """The guard on tool output runs the same patterns before the user sees the output."""
    text = _long_texts()[name][:100_000]
    start = time.process_time()
    mask.secret_redactor.redact_secrets_with_count(text)
    spent = time.process_time() - start
    print(f"100 KB {name}: {spent:.3f}s")
    assert spent < 0.5


@pytest.mark.parametrize("text", ["token: {}", "the token is {}"])
@pytest.mark.parametrize("piece", ["1-", "a-", "ab1.", "abc2;", "1;", "Abc&"])
def test_a_short_text_never_takes_long(text: str, piece: str) -> None:
    """Two ways to read one piece double the time with every further piece."""
    hostile = text.format(piece * 20 + "a1b2c3d4e5")
    start = time.process_time()
    mask.secret_redactor.redact_secrets(hostile)
    assert time.process_time() - start < 0.1


def test_a_long_value_in_a_secret_field_never_takes_long() -> None:
    start = time.process_time()
    mask.secret_redactor.mask_secret_values({"token": "Abc" * 30_000 + "!"})
    assert time.process_time() - start < 0.5


def test_a_one_megabyte_tool_result_is_captured_inside_the_hook_budget(
    jdir: Path,
) -> None:
    stdin = mask._stdin("tool_result", mask.CONTROL + _long_texts()["ordinary"], {})
    start = time.monotonic()
    for script in mask._SURFACES["tool_result"][0]:
        mask._run_script(script, stdin, jdir)
    mask._wait_for(jdir, 1, 3)
    spent = time.monotonic() - start
    print(f"AC6g whole capture of 1 MB: {spent:.2f}s")
    assert spent < bounded.DEFAULT_BUDGET_S


_SHORT_UNITS = [
    "A",
    "a",
    "1",
    "AB",
    "Ab",
    "aB",
    "a1",
    "A1",
    "_",
    "A_",
    "a.",
    "ab1",
    "(",
    "a,",
]


@pytest.mark.parametrize(
    "label", ["token: ", "api_key: ", "password=", "the token is "]
)
@pytest.mark.parametrize("unit", _SHORT_UNITS)
def test_a_short_row_of_one_piece_takes_no_time(unit: str, label: str) -> None:
    """A way to read a name twice doubles the time with every piece: 40 are enough."""
    text = "\n".join(
        label + (unit * 38)[:38] + tail
        for tail in ("abcd", "_replace_me", "!", "(", ",x")
    )
    start = time.process_time()
    mask.secret_redactor.redact_secrets(text)
    assert time.process_time() - start < 0.5


def test_a_name_with_many_label_words_costs_no_more_than_one() -> None:
    """Each label word of one name must not read the value again."""

    def cost(words: int) -> float:
        block = "token" * words + ":aab"
        text = (block * (100_000 // len(block) + 1))[:100_000]
        spent = []
        for _ in range(3):
            start = time.process_time()
            mask.secret_redactor.redact_secrets(text)
            spent.append(time.process_time() - start)
        return min(spent)

    assert cost(11) < 2 * cost(1)
