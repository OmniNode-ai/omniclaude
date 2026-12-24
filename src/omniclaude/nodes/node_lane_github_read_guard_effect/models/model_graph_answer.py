# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""What the code graph said, and the commits of the checkout asked about (OMN-26202)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ModelGraphAnswer(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    #: ``found``, ``not-found``, ``failed`` or ``timeout``.
    status: str
    answered_from: str = ""
    checkout_commits: tuple[str, ...] = ()
