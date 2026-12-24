# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""One structure-shaped search and the graph question that answers it (OMN-26202)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ModelSearchCandidate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    question: str
    repo: str
    #: The checkout the search walks, whose commits the graph's answer is compared with.
    checkout: str
    #: The question's argument flag and value; both empty for a question that takes none.
    flag: str = ""
    value: str = ""
