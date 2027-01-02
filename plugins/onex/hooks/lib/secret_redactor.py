#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The mask of keys and passwords in hook events and agent-produced text (OMN-19551)."""

# What it looks for, and what it cannot catch, is in hooks/contracts/secret_mask.json.
# This file reads and applies it, with the standard library only. Without that file
# importing this one raises SecretMaskNotLoadedError: no event is queued, the guard of
# the Bash output withholds it, and the guard of a subagent's last message blocks it.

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


#: Stands where a secret stood.
_MARK = "***REDACTED***"

_PARTS: dict[str, str] = {}


def _fill(rows: list[str]) -> str:
    return re.sub(r"\{\{(\w+)\}\}", lambda found: _PARTS[found[1]], "".join(rows))


def _build(entry: dict[str, Any]) -> re.Pattern[str]:
    flags = sum(re.RegexFlag[flag] for flag in entry.get("flags", ()))
    return re.compile(_fill(entry["pattern"]), flags)


def _build_rule(rule: dict[str, Any]) -> tuple[re.Pattern[str], str]:
    pattern, replacement = _build(rule), rule["replace"]
    # sub() reads the replacement also when nothing matches, so a group that the
    # pattern does not have is refused here and not at the first event.
    pattern.sub(replacement, "")
    return pattern, replacement


try:
    _DATA = json.loads(_MASK_FILE.read_text(encoding="utf-8"))
    for _name, _part in _DATA["parts"].items():
        _PARTS[_name] = _fill(_part["pattern"])
    SECRET_PATTERNS = [_build_rule(rule) for rule in _DATA["rules"]]
    _FIELD = SimpleNamespace(**{k: _build(v) for k, v in _DATA["fields"].items()})
    #: The name of each rule, in the same order. A guard prints these.
    PATTERN_IDS = tuple(str(rule["id"]) for rule in _DATA["rules"])
    #: For a private key that runs over several strings.
    _KEY_BLOCK = SECRET_PATTERNS[PATTERN_IDS.index("private-key")][0]
except Exception as exc:
    fault = f"secret_mask.json is missing or broken ({type(exc).__name__})"
    raise SecretMaskNotLoadedError(fault) from None

_is_password = _FIELD.password_field.search
_is_secret = _FIELD.secret_field.fullmatch

#: A pair of brackets is one kind of sign.
_OPENING = str.maketrans(")]}>", "([{<")


#: The masked text, and how many masks were set.
class RedactionResult(NamedTuple):
    text: str
    redacted_count: int


def redact_secrets_with_count(text: str) -> RedactionResult:
    """The masked text, and how many masks were set."""
    redacted_count = 0
    for pattern, replacement in SECRET_PATTERNS:
        # subn() counts the replacements, whatever groups the pattern has.
        text, count = pattern.subn(replacement, text)
        redacted_count += count
    return RedactionResult(text=text, redacted_count=redacted_count)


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


def _walk(value: Any, act: Any, far: Any = (0, 0, ""), near: Any = (1, 0, "")) -> Any:
    """``value`` with ``act((far, near), string)`` in the place of each string in it."""
    # ``near`` is the place in the innermost list and ``far`` the one in the list around
    # it: the list's id (0 and 1 are none), the item's index, the steps within the item.
    # No more than these two, so the work for a string does not grow with its depth.
    if isinstance(value, dict):
        return {k: _walk(v, act, (*far, k), (*near, k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_walk(v, act, (*near, n), (id(value), n)) for n, v in enumerate(value)]
    return act((far, near), value) if isinstance(value, str) else value


def _mask_key_lines(value: Any) -> Any:
    """``value`` with each private key masked that runs over several items of a list."""
    # The lines of a diff (structuredPatch) or of a listing are one string each, or one
    # string in an object or a pair each, so no string holds a whole key.
    texts: dict[tuple[Any, ...], str] = {}
    # A copy first: a list that is in ``value`` twice would have one id for two places.
    value = _walk(value, lambda _, text: text)
    _walk(value, texts.setdefault)
    # A column holds the strings that stand at the same place in the items of one list.
    columns: dict[Any, list[Any]] = {}
    for place in texts:
        for items, _, *inside in place:
            columns.setdefault((items, *inside), []).append(place)
    # What to mask in a string: the part of a key that began before it, and the last one
    # that begins in it. Any other key in it is whole, and the pattern itself masks it.
    parts: dict[tuple[Any, bool], tuple[int, int]] = {}
    for (_, *inside), column in columns.items():
        row = at = 0
        starts = [0, *(at := at + len(texts[place]) + 1 for place in column)]
        joined = "\n".join(texts[place] for place in column)
        for match in (_FIELD.key_items if inside else _KEY_BLOCK).finditer(joined):
            low, high = match.span()
            row = next(r for r in range(row, len(column)) if starts[r + 1] > low)
            last = next(r for r in range(row, len(column)) if starts[r + 1] >= high)
            # Only an item that is a string itself is masked for a key within it; any
            # other key within one string is left to the pattern.
            for r in range(row, last + 1) if last > row or not inside else ():
                part = max(low - starts[r], 0), high - starts[r]
                name = column[r], low < starts[r]
                parts[name] = max(part, parts.get(name, part))
    # The later part of a string first, so that the other one keeps its place.
    for (place, _), (low, high) in sorted(parts.items(), key=lambda part: part[0][1]):
        if texts[place][low:high]:
            texts[place] = texts[place][:low] + _MARK + texts[place][high:]
    return _walk(value, lambda place, _: texts[place])


def _mask_text(text: str) -> str:
    # JSON written by a hook is masked value by value and written back the same
    # way: its escapes (\n, \") would otherwise read as part of a value.
    if text[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
            for separators in ((", ", ": "), (",", ":")):
                style: Any = {"ensure_ascii": False, "separators": separators}
                if text == json.dumps(parsed, **style):
                    return json.dumps(_mask(parsed), **style)
        except (ValueError, RecursionError):
            pass  # not JSON, or nested too deep: plain text
    return redact_secrets(text)


def _mask_list(items: list[Any], field: str) -> list[Any]:
    masked = []
    before: Any = None
    for item in items:
        label = field
        if isinstance(before, str) and isinstance(item, str):
            if _FIELD.flag.fullmatch(before) and not item.startswith("-"):
                label = before.lstrip("-")  # ["--password", "x"]
            elif len(items) == 2 and _is_secret(before):
                label = before if not _is_password(before) else field
        masked.append(_mask_value(item, label, inner=label == field))
        before = item
    return masked


def _mask_value(value: Any, field: str = "", *, inner: bool = False) -> Any:
    """``field`` names what holds the value; ``inner``: a list or dict in between."""
    password, secret = bool(_is_password(field)), _is_secret(field)
    if isinstance(value, dict):
        # A Kubernetes env entry: {"name": "DB_PASSWORD", "value": "x"}.
        entry = value.get("name")
        around = field if password or secret else ""
        masked: dict[Any, Any] = {}
        for key, item in value.items():
            name = redact_secrets(key) if isinstance(key, str) else key
            while name in masked:  # two masked names must not drop a value
                name = f"{name}_"
            own = key if isinstance(key, str) else ""
            if own == "value" and isinstance(entry, str):
                own = entry
            holder = _is_password(own) or _is_secret(own)
            # A password's holder names all of it, a key's all but what describes it.
            described = not password and _FIELD.describes.fullmatch(own)
            if around and not holder and not described:
                own = around
            masked[name] = _mask_value(item, own, inner=not holder)
        return masked
    if isinstance(value, (list, tuple)):
        return _mask_list(list(value), field)
    if not isinstance(value, str):
        return value
    text = _mask_text(value)
    # What is left beside a mark counts too.
    if secret and not password and _is_random(text.replace(_MARK, "").strip()):
        return _MARK
    if _MARK in text or not (password or secret):
        return text
    shape = _FIELD.secret_value
    if password:
        shape = _FIELD.inner_password_value if inner else _FIELD.password_value
    return _MARK if shape.fullmatch(text) else text


def _mask(value: Any) -> Any:
    has_key = "PRIVATE KEY" in repr(value)
    return _mask_value(_mask_key_lines(value) if has_key else value)


def mask_secret_values(value: Any) -> Any:
    """``value`` with the keys and passwords in its strings masked, the rest as it was."""
    # Raises SecretMaskError on any fault: what cannot be masked is not queued (OMN-19551).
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
