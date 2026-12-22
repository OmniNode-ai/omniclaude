# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Where a dead-lettered hook-emit journal record went (OMN-23976).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelJournalDeadLetterResult(BaseModel):
    """The dead-letter path, or ``None`` when the record stayed queued."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dead_letter_path: str | None = Field(default=None)
