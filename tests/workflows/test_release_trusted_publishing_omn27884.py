# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-27884: the release workflow publishes to PyPI with trusted publishing.

AC1: the release job holds ``id-token: write``, ``uv publish`` demands trusted
publishing, and no PyPI token secret is read. Fails at the merge base, where
the job passes ``secrets.PYPI_TOKEN`` to ``uv publish --token``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import yaml

pytestmark = pytest.mark.unit

WORKFLOW_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / ".github"
    / "workflows"
    / "release.yml"
)


def _release_job() -> dict[str, Any]:
    doc = yaml.safe_load(WORKFLOW_PATH.read_text(encoding="utf-8"))
    return cast("dict[str, Any]", doc["jobs"]["release"])


def test_release_workflow_reads_no_pypi_token() -> None:
    text = WORKFLOW_PATH.read_text(encoding="utf-8")
    assert "PYPI_TOKEN" not in text
    assert "UV_PUBLISH_TOKEN" not in text


def test_release_job_requests_id_token() -> None:
    permissions = _release_job()["permissions"]
    assert permissions["id-token"] == "write"
    assert permissions["contents"] == "write"


def test_uv_publish_requires_trusted_publishing() -> None:
    steps = _release_job()["steps"]
    publish = [s for s in steps if s.get("name") == "Publish to PyPI"]
    assert len(publish) == 1
    run = publish[0]["run"]
    assert "uv publish --trusted-publishing always" in run
    assert "--token" not in run
