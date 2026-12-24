# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT
"""Fixtures for the additive binding rows (OMN-22016).

Drives the pinned omnimarket ``onex-claude-code-hook`` entry against the real context-pack
orchestrator through a receipt-mode client double (no bus).
"""

from __future__ import annotations

import hashlib
import io
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import yaml
from omnibase_core.enums.enum_context_factor import EnumContextFactor
from omnibase_core.enums.enum_context_source_status import EnumContextSourceStatus
from omnibase_core.models.context.model_context_access import ModelContextAccess
from omnibase_core.models.context.model_context_source_entry import (
    ModelContextSourceEntry,
)
from omnibase_core.models.context.model_context_source_result import (
    ModelContextSourceResult,
)
from omnimarket.handlers.routing.task_class_contract_path import (
    TASK_CLASS_CONTRACT_PACKAGED_DEFAULT_PATH,
)
from omnimarket.models.context_pack_orchestrator import (
    ModelContextPackCommand,
    ModelContextPackRequest,
)
from omnimarket.nodes.node_claude_code_hook_adapter_effect.models import (
    ModelReceiptEvent,
)
from omnimarket.nodes.node_claude_code_hook_adapter_effect.runtime_claude_code_hook_cli import (
    main,
)
from omnimarket.nodes.node_context_pack_orchestrator.handlers import (
    HandlerContextPackOrchestratorRuntime,
)

if TYPE_CHECKING:
    from omnibase_core.models.context.model_context_source_request import (
        ModelContextSourceRequest,
    )

ROWS = {
    "session_start": "SessionStart",
    "agent_spawn": "SubagentStart",
    "per_prompt": "UserPromptSubmit",
}
BUDGETS_MS = {"session_start": 5000, "agent_spawn": 3000, "per_prompt": 500}


class FixtureSource:
    """One context tier answering one fixed text."""

    synchronous_execution: ClassVar[bool] = True

    def __init__(self, factor: EnumContextFactor, text: str) -> None:
        self.factor = factor
        self.text = text

    def handle(self, request: ModelContextSourceRequest) -> ModelContextSourceResult:
        entry = ModelContextSourceEntry(
            factor=self.factor,
            text=self.text,
            source_ref=f"fixture/{self.factor.value}@0000000",
            text_sha256=hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
            status=EnumContextSourceStatus.RESOLVED,
            as_of=datetime(2026, 11, 3, tzinfo=UTC),
        )
        return ModelContextSourceResult(
            status=EnumContextSourceStatus.RESOLVED, entries=(entry,)
        )


def write_routing(path: Path) -> None:
    """The promoted task classes the context profiles load with."""
    packaged = yaml.safe_load(
        TASK_CLASS_CONTRACT_PACKAGED_DEFAULT_PATH.read_text(encoding="utf-8")
    )
    entry = {
        "gateway_exposure": "internal",
        "selection": {"priority": 0, "phrases": []},
        "transitions": packaged["transitions_default"],
    }
    classes = ("extraction_proposer", "context_compaction", "context_selection")
    path.write_text(
        yaml.safe_dump({"task_classes": dict.fromkeys(classes, entry)}),
        encoding="utf-8",
    )


def enabled_orchestrator(
    sentinel: str, *profiles: str
) -> HandlerContextPackOrchestratorRuntime:
    texts = {
        EnumContextFactor.SESSION_GOAL: f"goal {sentinel}",
        EnumContextFactor.OPERATOR_RULINGS: "2026-10-15T08:14:15Z | RULING | lane=x | r",
        EnumContextFactor.OPEN_WORK: "2026-10-17T22:36:14Z | CLAIM | lane=x | ticket=OMN-1",
        EnumContextFactor.LANE_RULES: "Squash-only.",
    }
    return HandlerContextPackOrchestratorRuntime(
        {factor: FixtureSource(factor, text) for factor, text in texts.items()},
        enabled_additive_profiles=profiles,
        implementation_identity=lambda: {"fixture": "a" * 64},
    )


class OrchestratorClient:
    """A receipt-mode client that hands the published command to a real orchestrator."""

    def __init__(self, orchestrator: HandlerContextPackOrchestratorRuntime) -> None:
        self.orchestrator = orchestrator
        self.deadlines_ms: list[int] = []

    def publish_and_await(self, **kwargs: Any) -> tuple[ModelReceiptEvent, ...]:
        self.deadlines_ms.append(kwargs["deadline_ms"])
        built = self.orchestrator.handle(
            ModelContextPackCommand(
                request=ModelContextPackRequest.model_validate(kwargs["payload"]),
                access=ModelContextAccess(tenant_id="lab"),
            )
        )
        return (
            ModelReceiptEvent(
                topic=kwargs["awaited_events"][0],
                payload=built.model_dump(mode="json"),
            ),
        )


def run_hook(row: str, client: Any, cwd: Path) -> tuple[int, str, str]:
    """One call of the real hook entry on a recorded hook input."""
    hook_input = {
        "session_id": "s-1",
        "hook_event_name": ROWS[row],
        "cwd": str(cwd),
        "source": "startup",
    }
    out, err = io.StringIO(), io.StringIO()
    code = main(
        ["--binding", row],
        client=client,
        stdin=io.StringIO(json.dumps(hook_input)),
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def journal_records(journal: Path) -> list[dict[str, Any]]:
    if not journal.exists():
        return []
    return [json.loads(p.read_text()) for p in sorted(journal.glob("*.json"))]
