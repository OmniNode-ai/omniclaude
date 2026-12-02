# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The state folders the drainer installer compares (OMN-20109).

Model ownership: PRIVATE to omniclaude.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ModelDrainerStateDirRequest(BaseModel):
    """The installer's folder and the operator env file that names the hooks'."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    installer_state_dir: str = Field(description="ONEX_STATE_DIR the unit will carry.")
    env_file: str = Field(description="The operator env file the hooks read.")
