# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Delegation routing package for omniclaude.

Its names load on first use (PEP 562, OMN-23413): importing one module, such
as sensitivity_gate, no longer imports every other one, bus_bootstrap and the
Kafka event bus included. That import took about 1.9 s of every prompt in
the Claude Code prompt hook (measured 2026-12-04).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omniclaude.delegation.bus_bootstrap import (
        ProtocolProjectionDatabaseSync,
        bootstrap_delegation_bus,
    )
    from omniclaude.delegation.emitter import emit_task_delegated
    from omniclaude.delegation.evidence_bundle import (
        EnumBundleArtifact,
        EvidenceBundleWriter,
        ModelBifrostResponse,
        ModelBundleReceipt,
        ModelCostEvent,
        ModelQualityGateArtifact,
        ModelRunManifest,
        hash_prompt,
        new_bundle_id,
    )
    from omniclaude.delegation.inprocess_runner import (
        DelegationRunnerError,
        EnumDelegationTaskType,
        InProcessDelegationRunner,
    )
    from omniclaude.delegation.runner import (
        DelegationRunner,
        ModelBifrostRunnerResult,
        ModelDelegationAuditEvent,
    )
    from omniclaude.delegation.savings import ModelSavingsEstimate, SavingsCalculator
    from omniclaude.delegation.sensitivity_gate import (
        EnumSensitivityPolicy,
        ModelSensitivityResult,
        SensitivityGate,
    )

#: Each exported name and the module that defines it.
_DEFINED_IN: dict[str, str] = {
    "ProtocolProjectionDatabaseSync": "bus_bootstrap",
    "bootstrap_delegation_bus": "bus_bootstrap",
    "emit_task_delegated": "emitter",
    "EnumBundleArtifact": "evidence_bundle",
    "EvidenceBundleWriter": "evidence_bundle",
    "ModelBifrostResponse": "evidence_bundle",
    "ModelBundleReceipt": "evidence_bundle",
    "ModelCostEvent": "evidence_bundle",
    "ModelQualityGateArtifact": "evidence_bundle",
    "ModelRunManifest": "evidence_bundle",
    "hash_prompt": "evidence_bundle",
    "new_bundle_id": "evidence_bundle",
    "DelegationRunnerError": "inprocess_runner",
    "EnumDelegationTaskType": "inprocess_runner",
    "InProcessDelegationRunner": "inprocess_runner",
    "DelegationRunner": "runner",
    "ModelBifrostRunnerResult": "runner",
    "ModelDelegationAuditEvent": "runner",
    "ModelSavingsEstimate": "savings",
    "SavingsCalculator": "savings",
    "EnumSensitivityPolicy": "sensitivity_gate",
    "ModelSensitivityResult": "sensitivity_gate",
    "SensitivityGate": "sensitivity_gate",
}


def __getattr__(name: str) -> Any:
    module = _DEFINED_IN.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_DEFINED_IN})


__all__: list[str] = [
    "DelegationRunner",
    "DelegationRunnerError",
    "ProtocolProjectionDatabaseSync",
    "bootstrap_delegation_bus",
    "emit_task_delegated",
    "EnumBundleArtifact",
    "EnumDelegationTaskType",
    "EnumSensitivityPolicy",
    "EvidenceBundleWriter",
    "InProcessDelegationRunner",
    "ModelBifrostResponse",
    "ModelBifrostRunnerResult",
    "ModelBundleReceipt",
    "ModelCostEvent",
    "ModelDelegationAuditEvent",
    "ModelQualityGateArtifact",
    "ModelRunManifest",
    "ModelSavingsEstimate",
    "ModelSensitivityResult",
    "SavingsCalculator",
    "SensitivityGate",
    "hash_prompt",
    "new_bundle_id",
]
