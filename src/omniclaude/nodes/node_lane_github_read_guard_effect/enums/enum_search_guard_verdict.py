# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The counted outcome of one code graph search guard decision (OMN-26202)."""

from enum import StrEnum


class EnumSearchGuardVerdict(StrEnum):
    ALLOW = "allow"
    WOULD_REFUSE = "would-refuse"
    REFUSE = "refuse"
    CONFIG_REFUSED = "config-refused"
