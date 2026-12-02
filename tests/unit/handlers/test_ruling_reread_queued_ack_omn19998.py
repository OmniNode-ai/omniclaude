# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A lane's ACK queued in its relay outbox counts at the publish-time ruling re-read (OMN-19998).

Measured 2026-12-01 on a lab host: lane q-drv7218-0052d committed a change and the OMN-18645 push guard
refused its push five times although three ACK rows for the RULING of 2026-12-01T01:00:08Z sat in its ledger
copy marked ``relay=queued``. Five whys: (1) the guard found no ACK for the ruling; (2) it reads rows only
through the work-ledger reader node, which answers from the central ledger; (3) the lane's ACK was queued in
``ONEX_LEDGER_RELAY_OUTBOX`` (a lane with no signing principal queues instead of appending); (4) the launching
host appends the outbox only when the lane ends; (5) the lane could not end before it pushed, so the ACK the
push needs could never arrive first. The fix reads the lane's own queued ACK rows beside the central ones. The
rows below are the recorded ones; the ruling's digest is recomputed over the text used here.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

from omniclaude.handlers.ruling_reread_rows import ruling_reread_rows
from omniclaude.nodes.node_git_effect.handlers import handler_git_admission as guard

pytestmark = pytest.mark.unit

LANE = "q-drv7218-0052d"
CLAIM = (
    f"2026-12-01T00:59:15Z | CLAIM | lane={LANE} | ticket=OMN-19998 | actor=script:onex-remote-lane | "
    "model=claude-sonnet | est ~2 lane-hours; displaces a lane; (OMN-19998) | host=h053"
)
RULING = (
    "2026-12-01T01:00:08Z | RULING | lane=orchestrator-31d9-swarm | ticket=OMN-17427 | kind=decision | "
    '"%22Yes to all%22"'
)
DIGEST = hashlib.sha256(RULING.encode()).hexdigest()
QUEUED_ACK = (
    f"2026-12-01T01:31:45Z | ACK | from={LANE} | id=2026-12-01T01:31:45Z-{LANE} | to=orchestrator-31d9-swarm | "
    f"re=2026-12-01T01:00:08Z | ruling=2026-12-01T01:00:08Z | ruling-sha256={DIGEST} | lane={LANE} | "
    "Read the RULING of 2026-12-01T01:00:08Z; it does not touch this lane's scope."
)

FAKE = """\
import os, sys
argv = sys.argv[1:]
kinds = [argv[i + 1] for i, a in enumerate(argv) if a == "--kind"]
for raw in open(os.environ["FAKE_LEDGER_ROWS"]).read().splitlines():
    if kinds and raw.split(" | ")[1] not in kinds:
        continue
    print(raw)
"""


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    script = tmp_path / "fake_reader.py"
    script.write_text(FAKE, encoding="utf-8")
    wrapper = tmp_path / "reader"
    wrapper.write_text(
        f'#!/bin/sh\nexec {sys.executable} {script} "$@"\n', encoding="utf-8"
    )
    wrapper.chmod(0o755)
    central = tmp_path / "central.txt"
    central.write_text(
        "\n".join([CLAIM, RULING]) + "\n", encoding="utf-8"
    )  # no ACK reached it
    outbox = tmp_path / "ledger-outbox.rows"
    outbox.write_text(QUEUED_ACK + "\n", encoding="utf-8")
    monkeypatch.delenv("ONEX_LANE_ID", raising=False)
    for key, value in {
        "ONEX_LANE": LANE,
        "FAKE_LEDGER_ROWS": str(central),
        "ONEX_LEDGER_READER_PYTHON": str(wrapper),
        "ONEX_STATE_DIR": str(tmp_path / "state"),
        "ONEX_LEDGER_RELAY_OUTBOX": str(outbox),
    }.items():
        monkeypatch.setenv(key, value)
    return {"outbox": outbox}


def test_the_queued_ack_admits_the_push(env: dict[str, Path]) -> None:
    assert guard.ruling_reread_refusal(os.environ) is None


def test_the_queued_ack_is_among_the_rows_read(env: dict[str, Path]) -> None:
    assert QUEUED_ACK in ruling_reread_rows("r", LANE, environ=os.environ)


def test_without_the_outbox_the_ruling_is_still_pending(
    env: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Positive control: the recorded refusal. Central holds no ACK, so only the outbox made the pass above.
    monkeypatch.delenv("ONEX_LEDGER_RELAY_OUTBOX")
    reason = guard.ruling_reread_refusal(os.environ)
    assert reason and "ACK requires" in reason


def test_a_queued_ack_with_the_wrong_digest_does_not_count(
    env: dict[str, Path],
) -> None:
    env["outbox"].write_text(
        QUEUED_ACK.replace(DIGEST, "0" * 64) + "\n", encoding="utf-8"
    )
    assert "ACK requires" in (guard.ruling_reread_refusal(os.environ) or "")


def test_another_lanes_queued_ack_does_not_count(env: dict[str, Path]) -> None:
    env["outbox"].write_text(
        QUEUED_ACK.replace(LANE, "peer-lane") + "\n", encoding="utf-8"
    )
    assert "ACK requires" in (guard.ruling_reread_refusal(os.environ) or "")


def test_only_ack_rows_are_taken_from_the_outbox(env: dict[str, Path]) -> None:
    claim = CLAIM.replace("2026-12-01T00:59:15Z", "2026-12-01T01:35:00Z")
    env["outbox"].write_text(claim + "\n", encoding="utf-8")
    assert claim not in ruling_reread_rows("r", LANE, environ=os.environ)
