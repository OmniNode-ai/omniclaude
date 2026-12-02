# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The counts of one journal migration pass (OMN-20109).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelJournalLegacyMigrationResult(BaseModel):
    """Records converted in place and records moved to quarantine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    migrated: int = Field(default=0, description="Records converted in place.")
    quarantined: int = Field(default=0, description="Records moved to quarantine.")
