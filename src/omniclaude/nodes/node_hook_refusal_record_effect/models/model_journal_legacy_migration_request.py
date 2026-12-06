# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One streamed legacy-topic migration pass over the hook-emit journal (OMN-20109).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelJournalLegacyMigrationRequest(BaseModel):
    """The journal to migrate and how much of its head to look at."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    journal_dir: str = Field(description="The hook-emit journal directory.")
    limit: int | None = Field(
        default=None,
        description="Examine only this many of the oldest records; None streams all.",
    )
    quarantine_dirname: str = Field(
        default="quarantine", description="Directory under the journal for the rest."
    )
