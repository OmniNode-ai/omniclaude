# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The verdict of the drainer installer's state-folder check (OMN-20109).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelDrainerStateDirResult(BaseModel):
    """``matches`` is true when the hooks name no folder or the same one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    matches: bool = Field(description="Whether the installer may proceed.")
    hooks_state_dir: str = Field(default="", description="The hooks' ONEX_STATE_DIR.")
    env_file: str = Field(default="", description="The env file it was read from.")
