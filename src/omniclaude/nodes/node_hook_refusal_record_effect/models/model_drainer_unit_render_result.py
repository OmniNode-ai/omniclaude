# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The rendered hook-emit drainer unit (OMN-23976).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelDrainerUnitRenderResult(BaseModel):
    """Unit text, and the commit it records (empty for the clone)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    unit_text: str = Field(description="The systemd unit to install.")
    revision_sha: str = Field(default="", description="Commit the unit runs.")
