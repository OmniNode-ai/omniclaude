# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""OMN-21328: the retired transcript S3 archive stays removed."""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
UNIT = "ai.omninode.transcript-s3-archive"
SCRIPT = "scripts/transcript-s3-archive-sync.sh"


@pytest.mark.parametrize("path", [SCRIPT, f"scripts/launchd/{UNIT}.plist"])
def test_retired_archive_file_is_absent(path: str) -> None:
    assert not (ROOT / path).exists()


@pytest.mark.parametrize(
    ("path", "name"),
    [
        ("scripts/tick-bundle-install.sh", UNIT),
        ("scripts/tick-bundle-uninstall.sh", UNIT),
        (".onex_ratchets/canonical_file_shape_baseline.txt", SCRIPT),
    ],
)
def test_nothing_still_names_the_retired_archive(path: str, name: str) -> None:
    assert name not in (ROOT / path).read_text(encoding="utf-8")
