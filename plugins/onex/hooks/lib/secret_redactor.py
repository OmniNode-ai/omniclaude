#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The mask of keys and passwords in hook events and agent-produced text.

What it looks for, and what it cannot catch, is in ``hooks/contracts/secret_mask.json``
(OMN-19551). This file reads and applies it, with the standard library only. Without that
file importing this one raises SecretMaskNotLoadedError: no event is queued, the guard of
the Bash output withholds it, and the guard of a subagent's last message blocks it.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NamedTuple

_MASK_FILE = Path(__file__).resolve().parents[1] / "contracts/secret_mask.json"


class SecretMaskNotLoadedError(ImportError):
    """The data file is missing or broken. The message quotes nothing of it."""


class SecretMaskError(RuntimeError):
    """The mask failed. The message names the fault's type, never a value."""


_PARTS: dict[str, str] = {}


def _fill(rows: list[str]) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda found: _PARTS[found[1]], "".join(rows))


def _build(entry: dict[str, Any]) -> re.Pattern[str]:
    flags = sum(re.RegexFlag[flag] for flag in entry.get("flags", ()))
    return re.compile(_fill(entry["pattern"]), flags)


try:
    _DATA = json.loads(_MASK_FILE.read_text(encoding="utf-8"))
    for _name, _part in _DATA["parts"].items():
        _PARTS[_name] = _fill(_part["pattern"])
    SECRET_PATTERNS = [(_build(rule), str(rule["replace"])) for rule in _DATA["rules"]]
    _FIELD = SimpleNamespace(**{k: _build(v) for k, v in _DATA["fields"].items()})
    #: The name of each rule, in the same order. A guard prints these.
    PATTERN_IDS = tuple(str(rule["id"]) for rule in _DATA["rules"])
    #: For a private key whose lines are the elements of a list.
    _KEY_BLOCK = SECRET_PATTERNS[PATTERN_IDS.index("private-key")][0]
except Exception as exc:
    fault = f"secret_mask.json is missing or broken ({type(exc).__name__})"
    raise SecretMaskNotLoadedError(fault) from None

#: A pair of brackets is one kind of sign.
_OPENING = str.maketrans(")]}>", "([{<")


class RedactionResult(NamedTuple):
    """Result of secret redaction."""

    text: str
    redacted_count: int


def redact_secrets_with_count(text: str) -> RedactionResult:
    """The masked text, and how many masks were set."""
    result = text
    redacted_count = 0

    for pattern, replacement in SECRET_PATTERNS:
        # subn() returns (new_string, number_of_substitutions_made)
        # This count is accurate regardless of capturing groups in the pattern
        result, count = pattern.subn(replacement, result)
        redacted_count += count

    return RedactionResult(text=result, redacted_count=redacted_count)


def redact_secrets(text: str) -> str:
    """``text`` with its secrets masked, wherever in it they stand."""
    return redact_secrets_with_count(text).text


def contains_secrets(text: str) -> bool:
    """Whether any pattern is found in ``text``."""
    return any(pattern.search(text) for pattern, _ in SECRET_PATTERNS)


def _is_random(text: str) -> bool:
    """Whether ``text``, the whole value of a secret field, is more than names."""
    if not _FIELD.whole_value.fullmatch(text) or not _FIELD.letter.search(text):
        return False
    call = _FIELD.call.match(text)
    # A call's name has a word in it; a random x7[... only looks like one.
    if call and len(text) >= 12 and not _FIELD.word.search(call[1]):
        call = None
    # Signs of three kinds or more between pieces of about three characters are no names.
    signs = _FIELD.sign.findall(text.translate(_OPENING))
    pieces = [part for part in _FIELD.between_pieces.split(text) if part]
    if not call and len(set(signs)) >= 3 and len("".join(pieces)) <= 3.5 * len(pieces):
        return True
    parts = _FIELD.between_pieces.split(call[1] if call else text)
    if all(len(part) <= 128 and _FIELD.name.fullmatch(part) for part in parts):
        return False
    # Letters alone need the length of a key.
    return any(c.isdigit() for c in text) or len(text) >= 12


def _mask_key_lines(items: list[Any]) -> list[Any]:
    """``items`` with every part of a private key that runs over several strings masked.

    The lines of a diff (``structuredPatch``) or of a listing are one string each,
    so no string holds a whole key. The list keeps its length.
    """
    texts = [item if isinstance(item, str) else "" for item in items]
    joined = "\n".join(texts)
    if "PRIVATE KEY" not in joined:
        return items
    masked = list(items)
    for match in _KEY_BLOCK.finditer(joined):
        start = 0
        for index, text in enumerate(texts):
            low, high = max(match.start(), start), min(match.end(), start + len(text))
            if low < high:
                masked[index] = (
                    text[: low - start] + "***REDACTED***" + text[high - start :]
                )
            start += len(text) + 1
    return masked


def _mask_text(text: str) -> str:
    # JSON written by a hook is masked value by value and written back the same
    # way: its escapes (\n, \") would otherwise read as part of a value.
    if text[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
            for separators in ((", ", ": "), (",", ":")):
                if text == json.dumps(
                    parsed, ensure_ascii=False, separators=separators
                ):
                    return json.dumps(
                        _mask(parsed), ensure_ascii=False, separators=separators
                    )
        except (ValueError, RecursionError):
            pass  # not JSON, or nested too deep: plain text
    return redact_secrets(text)


def _mask_list(items: list[Any], field: str) -> list[Any]:
    masked = []
    before: Any = None
    for item in _mask_key_lines(items):
        label = field
        if isinstance(before, str) and isinstance(item, str):
            if _FIELD.flag.fullmatch(before) and not item.startswith("-"):
                label = before.lstrip("-")  # ["--password", "x"]
            elif len(items) == 2 and _FIELD.secret_field.fullmatch(before):
                label = before if not _FIELD.password_field.search(before) else field
        masked.append(_mask(item, label, inner=label == field))
        before = item
    return masked


def _mask(value: Any, field: str = "", *, inner: bool = False) -> Any:
    """``field`` names what holds the value; ``inner``: a list or dict in between."""
    if isinstance(value, dict):
        # A Kubernetes env entry: {"name": "DB_PASSWORD", "value": "x"}.
        entry = value.get("name")
        password = bool(_FIELD.password_field.search(field))
        around = field if password or _FIELD.secret_field.fullmatch(field) else ""
        masked: dict[Any, Any] = {}
        for key, item in value.items():
            name = redact_secrets(key) if isinstance(key, str) else key
            while name in masked:  # two masked names must not drop a value
                name = f"{name}_"
            own = key if isinstance(key, str) else ""
            if own == "value" and isinstance(entry, str):
                own = entry
            holder = _FIELD.password_field.search(own) or _FIELD.secret_field.fullmatch(
                own
            )
            # A password's holder names all of it, a key's all but what describes it.
            if (
                around
                and not holder
                and (password or not _FIELD.describes.fullmatch(own))
            ):
                own = around
            masked[name] = _mask(item, own, inner=not holder)
        return masked
    if isinstance(value, (list, tuple)):
        return _mask_list(list(value), field)
    if not isinstance(value, str):
        return value
    text = _mask_text(value)
    secret = not _FIELD.password_field.search(field) and _FIELD.secret_field.fullmatch(
        field
    )
    # What is left beside a mark counts too.
    if secret and _is_random(text.replace("***REDACTED***", "").strip()):
        return "***REDACTED***"
    if "***REDACTED***" in text:
        return text
    if _FIELD.password_field.search(field):
        shape = _FIELD.inner_password_value if inner else _FIELD.password_value
    elif secret:
        shape = _FIELD.secret_value
    else:
        return text
    return "***REDACTED***" if shape.fullmatch(text) else text


def mask_secret_values(value: Any) -> Any:
    """``value`` with the keys and passwords in its strings masked, the rest as it was.

    Raises SecretMaskError on any fault: what cannot be masked is not queued (OMN-19551).
    """
    try:
        return _mask(value)
    except Exception as exc:  # the fault may quote the value
        raise SecretMaskError(f"masking failed ({type(exc).__name__})") from None


def load_handler(source: Path, relative: str, name: str) -> ModuleType | None:
    """Run a handler by its file: in a checkout, else in the installed package."""
    path: Path | None = source
    if not source.is_file():
        # Found without executing the package's expensive __init__.
        package = importlib.machinery.PathFinder.find_spec("omniclaude")
        roots = (package.submodule_search_locations if package else None) or []
        path = next((p for r in roots if (p := Path(r) / relative).is_file()), None)
    spec = path and importlib.util.spec_from_file_location(name, path)
    if not spec or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
