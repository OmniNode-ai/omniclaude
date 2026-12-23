# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""A private caller's merge group takes its queue runners in the reusable gates (OMN-26815)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
GATES = {
    "reject-deploy-gate-skip.yml": "scan-skip-tokens",
    "kb-doc-gate-reusable.yml": "kb-doc-gate",
}
SELECTOR = (
    "${{ github.event.repository.private && ( "
    "github.event_name == 'merge_group' "
    "&& fromJSON(vars.PRIVATE_CI_MQ_RUNS_ON || vars.OMNI_TRUSTED_CI_RUNS_ON_JSON) "
    "|| fromJSON(vars.OMNI_TRUSTED_CI_RUNS_ON_JSON) "
    ") || 'ubuntu-latest' }}"
)


@pytest.mark.parametrize("name", sorted(GATES))
def test_the_queue_runners_are_taken_only_by_a_private_merge_group(name: str) -> None:
    """The queue arm sits inside the private-caller test and names merge_group first.

    A public caller gets ubuntu-latest and reads no variable; a private caller
    on any other event, or with no queue variable, takes the trusted variable.
    """
    document = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    runs_on = " ".join(document["jobs"][GATES[name]]["runs-on"].split())
    assert runs_on == SELECTOR


def test_the_placement_gate_takes_the_queue_runners_by_literal_label() -> None:
    """The placement gate judges the routing variables, so it names its labels.

    A private merge group takes the merge queue runners; a private pull request
    keeps the general runners; a public caller runs on ubuntu-latest.
    """
    document = yaml.safe_load(
        (WORKFLOWS / "private-repo-runner-placement-reusable.yml").read_text(
            encoding="utf-8"
        )
    )
    job = document["jobs"]["private-repo-runner-placement"]
    assert " ".join(job["runs-on"].split()) == (
        "${{ github.event.repository.private && "
        "(fromJSON(github.event_name == 'merge_group' "
        """&& '["omnibase-ci-mq"]' || '["self-hosted","omnibase-ci"]')) """
        "|| 'ubuntu-latest' }}"
    )
