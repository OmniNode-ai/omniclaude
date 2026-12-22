# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One render of the hook-emit drainer's systemd unit (OMN-23976).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelDrainerUnitRenderRequest(BaseModel):
    """What the installer knows about the host, and the revision it was asked for."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    template_path: str = Field(description="Unit template used when no revision.")
    workspace: str = Field(description="The workspace holding the omniclaude clone.")
    interpreter: str = Field(description="Python that runs the drainer.")
    state_dir: str = Field(description="ONEX state folder the drainer watches.")
    preserve_backlog: bool = False
    revision: str = Field(
        default="", description="Pushed branch or commit to run; empty runs the clone."
    )
    materialize: bool = Field(
        default=True, description="False renders only and writes no checkout."
    )
