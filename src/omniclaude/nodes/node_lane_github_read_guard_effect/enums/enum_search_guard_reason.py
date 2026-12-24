# SPDX-FileCopyrightText: 2026 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Why the code graph search guard decided as it did (OMN-26202)."""

from enum import StrEnum


class EnumSearchGuardReason(StrEnum):
    STRUCTURE_SEARCH = "structure-search"
    EXACT_TEXT = "exact-text"
    NON_CODE_FILE = "non-code-file"
    EXACT_PATH = "exact-path"
    ONE_DIRECTORY = "one-directory"
    OUTSIDE_REGISTRY = "outside-registry"
    NOT_A_SEARCH = "not-a-search"
    NAME_NOT_HELD = "name-not-held"
    STALE_INDEX = "stale-index"
    GRAPH_SLOW = "graph-slow"
    GRAPH_UNAVAILABLE = "graph-unavailable"
    OVERLAY_VALUE_MISSING = "overlay-value-missing"
