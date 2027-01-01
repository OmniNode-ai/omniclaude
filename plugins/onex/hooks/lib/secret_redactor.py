#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Secret redaction for hook event payloads and agent-produced text.

The patterns and the mask, and what they cannot catch, are in one standard library
module, ``src/omniclaude/handlers/secret_mask.py`` (OMN-19551). This file is how a hook
gets it: loaded by its path, because importing the package costs seconds (OMN-5138).

If that module cannot be loaded, importing this file raises SecretMaskNotLoadedError,
which names the type of the fault and quotes nothing. Then no event is queued, the guard of the Bash
output withholds the output and the guard of a subagent's last message blocks it.

Part of OMN-1889: Emit injection metrics + utilization signal. Extended under OMN-15062
(see subagent_secret_leak_guard.py).
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

_PACKAGE = Path(__file__).resolve().parents[4] / "src/omniclaude"
_MASK_FILE = "handlers/secret_mask.py"
#: The name under which ``omniclaude.hooks.schemas`` imports the same module.
_MASK_MODULE = "omniclaude.handlers.secret_mask"


def load_handler(source: Path, relative: str, name: str) -> ModuleType | None:
    """Run one stdlib handler of the package by its file; ``None`` if there is none.

    ``source`` is its place in a checkout and ``relative`` its place in the package.
    """
    path: Path | None = source
    if not source.is_file():
        # Plugin caches carry no src tree. Locate the installed package without
        # executing its expensive __init__; the verified plugin venv owns it.
        package = importlib.machinery.PathFinder.find_spec("omniclaude")
        roots = (package.submodule_search_locations if package else None) or []
        path = next((p for r in roots if (p := Path(r) / relative).is_file()), None)
    spec = path and importlib.util.spec_from_file_location(name, path)
    if not spec or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SecretMaskNotLoadedError(ImportError):
    """The mask module is missing or broken. The name alone says so in a log."""


def _load_mask() -> None:
    """Put the mask where the import below, and the package's own, find it."""
    if _MASK_MODULE in sys.modules:
        return
    mask = load_handler(_PACKAGE / _MASK_FILE, _MASK_FILE, _MASK_MODULE)
    if mask is None:
        raise FileNotFoundError(_MASK_FILE)
    sys.modules[_MASK_MODULE] = mask


try:
    _load_mask()
    from omniclaude.handlers.secret_mask import (
        PATTERN_IDS,
        SECRET_PATTERNS,
        RedactionResult,
        contains_secrets,
        mask_values,
        redact_secrets,
        redact_secrets_with_count,
    )
except Exception as exc:
    raise SecretMaskNotLoadedError(f"secret_mask: {type(exc).__name__}") from None


class SecretMaskError(RuntimeError):
    """The mask failed. The message names the fault's type, never a value."""


def mask_secret_values(value: Any) -> Any:
    """``value`` with the keys and passwords in its strings masked, the rest as it was.

    The one mask of the hook capture path (OMN-19551): the operator's yes of 2026-12-31
    in the group DM, for keys and passwords only. Raises :class:`SecretMaskError` on any
    fault: an event that cannot be masked is not queued.
    """
    try:
        return mask_values(value)
    except Exception as exc:  # the fault may quote the value
        raise SecretMaskError(f"masking failed ({type(exc).__name__})") from None


__all__ = [
    "PATTERN_IDS",
    "SECRET_PATTERNS",
    "SecretMaskError",
    "SecretMaskNotLoadedError",
    "RedactionResult",
    "load_handler",
    "redact_secrets",
    "redact_secrets_with_count",
    "contains_secrets",
    "mask_secret_values",
]
