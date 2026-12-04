# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Delegation routing package for omniclaude.

Names load on first use (PEP 562), so importing one module, such as
sensitivity_gate for the prompt hook, no longer imports the others,
bus_bootstrap and the Kafka event bus included (OMN-23413, measured
2026-12-04: about 1.9 s per prompt).
"""

from __future__ import annotations

import importlib

_MODULE_NAMES: dict[str, tuple[str, ...]] = {
    "bus_bootstrap": ("ProtocolProjectionDatabaseSync", "bootstrap_delegation_bus"),
    "emitter": ("emit_task_delegated",),
    "evidence_bundle": (
        "EnumBundleArtifact",
        "EvidenceBundleWriter",
        "ModelBifrostResponse",
        "ModelBundleReceipt",
        "ModelCostEvent",
        "ModelQualityGateArtifact",
        "ModelRunManifest",
        "hash_prompt",
        "new_bundle_id",
    ),
    "inprocess_runner": (
        "DelegationRunnerError",
        "EnumDelegationTaskType",
        "InProcessDelegationRunner",
    ),
    "runner": (
        "DelegationRunner",
        "ModelBifrostRunnerResult",
        "ModelDelegationAuditEvent",
    ),
    "savings": ("ModelSavingsEstimate", "SavingsCalculator"),
    "sensitivity_gate": (
        "EnumSensitivityPolicy",
        "ModelSensitivityResult",
        "SensitivityGate",
    ),
}

_DEFINED_IN: dict[str, str] = {
    name: module for module, names in _MODULE_NAMES.items() for name in names
}


def __getattr__(name: str) -> object:
    module = _DEFINED_IN.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(importlib.import_module(f"{__name__}.{module}"), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted({*globals(), *_DEFINED_IN})
