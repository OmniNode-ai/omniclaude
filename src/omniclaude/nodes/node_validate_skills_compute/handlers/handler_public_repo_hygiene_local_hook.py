#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Exported public-repo-hygiene hook entry: runs without the private vocabulary (OMN-19998).

The exported ``public-repo-hygiene`` hook in ``.pre-commit-hooks.yaml`` runs in a
consumer repository, where a contributor often cannot read the private denylist
vocabulary. This entry runs the strict gate, ``scripts/public_repo_hygiene_gate.py``,
unchanged and with every argument it was given, and adds one thing: with no
``OMNI_HYGIENE_VOCAB_PATH``, no ``--vocabulary`` and no CI environment (``CI`` or
``GITHUB_ACTIONS``), it writes an inert stand-in vocabulary to a temp directory (a
tracked one would match itself), prints a notice that CI runs the private classes,
and the shape-based classes still run. With a vocabulary, or in a CI environment,
it hands the gate the environment as it is, so the gate keeps failing closed.

Standard library only: pre-commit runs it from the hook repository's checkout,
where omniclaude's dependencies are not installed. Same fallback as the local
entry in this repository's ``.pre-commit-config.yaml``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

NOTICE = (
    "NOTICE - private hygiene vocabulary not available locally; private denylist "
    "classes are not evaluated here, CI runs them. Shape-based classes ran."
)
GATE = Path(__file__).resolve().parents[5] / "scripts" / "public_repo_hygiene_gate.py"
VOCABULARY_BASENAME = "public_repo_hygiene_vocabulary.yaml"
LAB_VOCABULARY_BASENAME = "public_repo_hygiene_lab_vocabulary.yaml"


def _needs_stand_in(arguments: list[str], environ: dict[str, str]) -> bool:
    return not (
        environ.get("OMNI_HYGIENE_VOCAB_PATH")
        or environ.get("CI")
        or environ.get("GITHUB_ACTIONS")
        or any(a == "--vocabulary" or a.startswith("--vocabulary=") for a in arguments)
    )


def _write_stand_in(directory: Path) -> Path:
    unique = f"nolocalvocab{os.getpid()}"
    stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    vocabulary = directory / VOCABULARY_BASENAME
    vocabulary.write_text(
        f"private_repo_names_resolved_at: {stamp}\n"
        f'private_repo_names:\n  - "{unique}"\n'
        'internal_kb_prose:\n  - "(?!)"\n'
        'host_nicknames:\n  - "(?!)"\n'
        'machine_path_patterns:\n  - "(?!)"\n'
        f'person_names:\n  - "{unique}"\n',
        encoding="utf-8",
    )
    (directory / LAB_VOCABULARY_BASENAME).write_text(
        f'lab_lane_ids:\n  - "{unique}"\n', encoding="utf-8"
    )
    return vocabulary


def run(arguments: list[str], environ: dict[str, str]) -> int:
    """Run the strict gate with ``arguments``; add the stand-in only when needed."""
    if not _needs_stand_in(arguments, environ):
        return subprocess.run(
            [sys.executable, str(GATE), *arguments], env=environ, check=False
        ).returncode
    sys.stderr.write(NOTICE + "\n")
    with tempfile.TemporaryDirectory() as directory:
        vocabulary = _write_stand_in(Path(directory))
        return subprocess.run(
            [sys.executable, str(GATE), *arguments],
            env={**environ, "OMNI_HYGIENE_VOCAB_PATH": str(vocabulary)},
            check=False,
        ).returncode


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:], dict(os.environ)))
