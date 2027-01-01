# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""Round-trip gate for the DoD writer/guard path alignment. [OMN-13323, OMN-20074]

Proves that the receipt the writer (``dod_evidence_runner.write_evidence_receipt``,
the ``/dod-verify`` writer) produces lands at the exact path the completion guard
(``pre_tool_use_dod_completion_guard.sh``) reads, so a passing ``/dod-verify``
actually unblocks Done.

OMN-20074: both sides use the repo-local ``<working_dir>/.evidence/<ticket>`` (the
receipt gate's caller mode). Neither reads ``onex_change_control``, ``OMNI_HOME``
or ``ONEX_EVIDENCE_ROOT``; the round trip runs with no ``onex_change_control`` on
disk.

These tests shell the real guard script and call the real writer. They do NOT
require Kafka, Postgres, or any external services (the writer emits nothing,
OMN-19153; the guard runs with ``KAFKA_BOOTSTRAP_SERVERS`` unset).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

HOOK_SCRIPT = str(
    REPO_ROOT
    / "plugins"
    / "onex"
    / "hooks"
    / "scripts"
    / "pre_tool_use_dod_completion_guard.sh"
)

# Import the writer from the skill lib (same pattern as tests/lib).
_RUNNER_DIR = REPO_ROOT / "plugins" / "onex" / "skills" / "_lib" / "dod-evidence-runner"
sys.path.insert(0, str(_RUNNER_DIR))

import dod_evidence_runner  # noqa: E402
from dod_evidence_runner import (  # noqa: E402
    EvidenceRunResult,
    resolve_evidence_output_dir,
    write_evidence_receipt,
)

_TICKET_ID = "OMN-13323"


def _write_pass_receipt(working_dir: Path) -> Path:
    return write_evidence_receipt(
        ticket_id=_TICKET_ID,
        contract_path="contract.yaml",
        run_result=EvidenceRunResult(total=1, verified=1, failed=0, skipped=0),
        working_dir=str(working_dir),
        output_dir=None,  # exercise the resolver, the /dod-verify default
    )


class TestWriterGuardPathAlignment:
    """The writer's default resolved path equals the guard's read path."""

    def test_writer_does_not_read_a_core_resolver_or_registry_root(self) -> None:
        assert not hasattr(dod_evidence_runner, "resolve_evidence_root")
        source = Path(dod_evidence_runner.__file__).read_text()
        assert "resolve_evidence_root" not in source
        assert "onex_change_control/evidence" not in source

    def test_ambient_env_does_not_steer_the_writer(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONEX_EVIDENCE_ROOT", str(tmp_path / "legacy"))
        monkeypatch.setenv("OMNI_HOME", str(tmp_path / "registry"))
        resolved = resolve_evidence_output_dir(_TICKET_ID, str(tmp_path / "wd"))
        assert resolved == tmp_path / "wd" / ".evidence" / _TICKET_ID
