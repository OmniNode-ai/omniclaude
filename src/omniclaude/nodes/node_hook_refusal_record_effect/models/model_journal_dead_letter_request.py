# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One hook-emit journal record to move into the dead-letter (OMN-23976).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelJournalDeadLetterRequest(BaseModel):
    """Which journal record is unpublishable, and how that was established."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    journal_dir: str = Field(description="The hook-emit journal directory.")
    journal_file: str = Field(description="File name of the record in that directory.")
    failures: int = Field(ge=1, description="Publish failures counted for it.")
    reason_kind: str = Field(
        default="broker_refused",
        description="consecutive_failures, event_class_proven_refused or broker_refused.",
    )
