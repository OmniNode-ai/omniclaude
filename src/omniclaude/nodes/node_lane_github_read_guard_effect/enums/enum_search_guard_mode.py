# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""The overlay's mode of the code graph search guard (OMN-26202)."""

from enum import StrEnum


class EnumSearchGuardMode(StrEnum):
    """WARN counts what it would refuse; BLOCK refuses it."""

    WARN = "warn"
    BLOCK = "block"
