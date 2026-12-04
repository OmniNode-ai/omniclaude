# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Importing one delegation module does not import the event bus (OMN-23413).

Measured 2026-12-04 with the onex 0.0.2 install on the NUC: the prompt hook
spent about 1.9 s importing omniclaude.delegation.sensitivity_gate, which needs
only re and pydantic, because the package's __init__ imported every module in
it, bus_bootstrap and the Kafka event bus included. The hook runs before every
prompt Claude Code sends. Failure modes:

  P1  importing sensitivity_gate (or task_classifier, through runner) still
      imports bus_bootstrap and omnibase_infra's Kafka event bus.
  P2  a name the package exported (`from omniclaude.delegation import X`) no
      longer resolves, or resolves to a different object.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

import omniclaude.delegation as delegation

pytestmark = pytest.mark.unit

_HEAVY = (
    "omniclaude.delegation.bus_bootstrap",
    "omnibase_infra.event_bus.event_bus_kafka",
)


def _loaded_after(statement: str) -> list[str]:
    """The heavy modules a fresh interpreter holds after ``statement``."""
    probe = (
        f"import json, sys\n{statement}\n"
        f"print(json.dumps([m for m in {list(_HEAVY)!r} if m in sys.modules]))"
    )
    done = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize(
    "statement",
    [
        "from omniclaude.delegation.sensitivity_gate import SensitivityGate",
        "from omniclaude.lib.task_classifier import TaskClassifier",
    ],
)
def test_one_module_does_not_import_the_event_bus(statement: str) -> None:
    """P1."""
    assert _loaded_after(statement) == []


def test_importing_the_bus_still_imports_the_bus() -> None:
    """Positive control for P1: the probe sees a module that is imported."""
    assert _loaded_after("import omniclaude.delegation.bus_bootstrap") != []


@pytest.mark.parametrize("name", sorted(delegation._DEFINED_IN))
def test_every_exported_name_still_resolves(name: str) -> None:
    """P2: each name is the object its own module defines."""
    value = getattr(delegation, name)
    assert value is getattr(sys.modules[value.__module__], value.__name__)
