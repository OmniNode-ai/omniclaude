# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Render the hook-emit drainer's systemd unit, optionally at a pushed revision.

OMN-23976: the unit always ran the canonical clone, so a drainer change could not
be installed and read before it merged. With a revision, the tree of that commit
is exported under the state folder, the unit runs from it, and the unit records
the commit. The clone is only read.
"""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

from omniclaude.nodes.node_hook_refusal_record_effect.models import (
    ModelDrainerUnitRenderRequest,
    ModelDrainerUnitRenderResult,
)

_TEMPLATE = "scripts/systemd/ai.omninode.hook-emit-drainer.service"
REVISION_KEY = "ONEX_HOOK_EMIT_DRAINER_REVISION"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    # A GIT_DIR inherited from a hook would override -C.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, check=False
    )


def _pushed_commit(repo: Path, revision: str) -> str:
    """The commit of a branch as origin has it, or of a commit origin contains."""
    for name in (f"origin/{revision}", revision):
        found = _git(repo, "rev-parse", "-q", "--verify", f"{name}^{{commit}}")
        sha = found.stdout.decode().strip()
        if (
            found.returncode == 0
            and _git(repo, "branch", "-r", "--contains", sha).stdout
        ):
            return sha
    raise ValueError(
        f"{revision} is not a pushed branch or commit that {repo} holds; "
        "push it and refresh the clone."
    )


def _export(repo: Path, sha: str, checkout: Path) -> None:
    if checkout.is_dir():
        return
    archive = _git(repo, "archive", sha)
    if archive.returncode != 0:
        raise ValueError(f"git archive {sha} failed: {archive.stderr.decode()}")
    partial = checkout.with_name(f"{sha}.partial.{os.getpid()}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(partial, filter="data")
    partial.rename(checkout)


def _quoted(value: str) -> str:
    """systemd quoting for Environment=, with literal percent specifiers escaped."""
    for raw, escaped in (("\\", "\\\\"), ('"', '\\"'), ("%", "%%")):
        value = value.replace(raw, escaped)
    return value.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")


class HandlerDrainerUnitRender:
    """Render one drainer unit from the installer's host facts."""

    def handle(
        self, request: ModelDrainerUnitRenderRequest
    ) -> ModelDrainerUnitRenderResult:
        sha = ""
        template = ""
        checkout = Path()
        if request.revision:
            repo = Path(request.workspace) / "omniclaude"
            sha = _pushed_commit(repo, request.revision)
            template = _git(repo, "show", f"{sha}:{_TEMPLATE}").stdout.decode()
            checkout = (
                Path(request.state_dir) / "branch-installs" / "hook-emit-drainer" / sha
            )
            if request.materialize:
                _export(repo, sha, checkout)
        else:
            template = Path(request.template_path).read_text(encoding="utf-8")
        text = template.replace("__STATE_DIR__", _quoted(request.state_dir))
        if sha:  # PYTHONPATH puts the checkout ahead of the venv's editable install.
            text = text.replace(
                "__OMNI_HOME__/omniclaude/plugins/", f"{checkout}/plugins/"
            )
            record = (
                f'Environment="PYTHONPATH={checkout}/src:{checkout}"\n'
                f"Environment={REVISION_KEY}={sha}\n"
            )
            text = text.replace("WorkingDirectory=", f"{record}WorkingDirectory=")
        text = text.replace("__OMNI_HOME__", request.workspace)
        text = text.replace("__PYTHON__", request.interpreter)
        text = text.replace(
            "__BACKLOG_ARGS__",
            " --preserve-backlog" if request.preserve_backlog else "",
        )
        tokens = ("__OMNI_HOME__", "__PYTHON__", "__STATE_DIR__", "__BACKLOG_ARGS__")
        if not text or any(token in text for token in tokens):
            raise ValueError(
                "rendered unit is empty or still contains unexpanded tokens."
            )
        return ModelDrainerUnitRenderResult(unit_text=text, revision_sha=sha)
