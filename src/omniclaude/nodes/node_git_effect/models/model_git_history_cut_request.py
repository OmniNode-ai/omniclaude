# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One git call as the history-cut check reads it (OMN-18984)."""

from pathlib import Path

from pydantic import BaseModel, ConfigDict


class ModelGitHistoryCutRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subcommand: str
    args: tuple[str, ...]
    expanded_args: tuple[str | None, ...]
    git_dirs: tuple[str | None, ...]
    lane: bool
    target: Path | None
    effective_cwd: Path
    registry_root: Path | None
    relocated: bool
    gate_bit_name: str
